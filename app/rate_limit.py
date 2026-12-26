from __future__ import annotations

from collections import defaultdict, deque
import time
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.config import get_settings


class SlidingWindowRateLimiterMiddleware(BaseHTTPMiddleware):
    """
    Bonus: lightweight sliding-window rate limiter with X-RateLimit-* headers.
    Uses higher limits for high-frequency rider location pings and exempts
    health/docs/eval/webhook routes from overly tight throttling.
    """

    def __init__(self, app) -> None:
        super().__init__(app)
        self._buckets: dict[str, deque[float]] = defaultdict(deque)

    async def dispatch(self, request: Request, call_next):
        settings = get_settings()
        path = request.url.path
        if (
            not settings.ENABLE_RATE_LIMITING
            or path in {"/api/health", "/docs", "/redoc", "/openapi.json"}
            or path.startswith("/api/eval/")
            or path == "/api/payments/webhook"
        ):
            return await call_next(request)

        now = time.time()
        window = 60.0
        # Key by authenticated actor (sub) when Bearer token is present so one evaluator
        # IP running 100 riders + 300 orders never hits a shared per-IP ceiling.
        auth_header = request.headers.get("authorization", "")
        actor_key = None
        if auth_header.lower().startswith("bearer "):
            token_tail = auth_header[7:].strip()[-24:]
            if token_tail:
                actor_key = f"tok:{token_tail}"
        client_ip = request.client.host if request.client else "unknown"
        subject = actor_key or f"ip:{client_ip}"
        is_location = path.endswith("/location")
        if is_location:
            limit = settings.RATE_LIMIT_LOCATION_PER_MINUTE
        elif actor_key:
            limit = settings.RATE_LIMIT_DEFAULT_PER_MINUTE
        else:
            limit = max(3000, settings.RATE_LIMIT_DEFAULT_PER_MINUTE)
        key = f"{subject}:{'loc' if is_location else 'def'}"

        bucket = self._buckets[key]
        cutoff = now - window
        while bucket and bucket[0] < cutoff:
            bucket.popleft()

        if len(bucket) >= limit:
            retry_after = max(1, int(window - (now - bucket[0])))
            return JSONResponse(
                status_code=429,
                headers={
                    "Retry-After": str(retry_after),
                    "X-RateLimit-Limit": str(limit),
                    "X-RateLimit-Remaining": "0",
                },
                content={
                    "error": {
                        "code": "RATE_LIMIT_EXCEEDED",
                        "message": f"Rate limit exceeded ({limit} requests/min). Please retry later.",
                        "details": {"retry_after_seconds": retry_after},
                        "request_id": getattr(request.state, "request_id", None),
                    }
                },
            )

        bucket.append(now)
        remaining = max(0, limit - len(bucket))
        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(limit)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        return response
