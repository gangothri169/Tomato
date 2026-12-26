from __future__ import annotations

from contextlib import asynccontextmanager
import logging
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware

from app.config import get_settings
from app.database import init_db
from app.dispatch import get_dispatch_service
from app.errors import AppError, error_response
from app.rate_limit import SlidingWindowRateLimiterMiddleware
from app.realtime import get_realtime_broker
from app.routes import (
    auth_routes,
    eval_routes,
    ops_routes,
    orders_routes,
    payments_routes,
    riders_routes,
    support_routes,
)

settings = get_settings()
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("tomato")


@asynccontextmanager
async def lifespan(app: FastAPI):
    import asyncio
    init_db()
    get_realtime_broker().bind_loop(asyncio.get_running_loop())
    dispatch = get_dispatch_service()
    await dispatch.start()
    logger.info("Tomato Live backend ready (eval_hooks=%s)", settings.ENABLE_EVAL_HOOKS)
    try:
        yield
    finally:
        await dispatch.stop()
        logger.info("Tomato Live backend stopped cleanly")


app = FastAPI(
    title="Tomato Live API",
    version="1.0.0",
    description=(
        "High-concurrency food delivery order dispatch & live tracking backend. "
        "Includes async queue-driven dispatch, atomic CAS offer acceptance, "
        "spatial-grid rider location ingestion (60s offline detection), SSE & WebSocket "
        "live tracking with dynamic ETA, HMAC-signed payment webhooks, grounded AI support, "
        "order batching, surge-aware assignment, and rate limiting."
    ),
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(SlidingWindowRateLimiterMiddleware)


@app.middleware("http")
async def attach_request_id(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:16]
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response


@app.exception_handler(AppError)
async def handle_app_error(request: Request, exc: AppError):
    return error_response(request, exc.code, exc.message, exc.status_code, exc.details)


@app.exception_handler(RequestValidationError)
async def handle_validation_error(request: Request, exc: RequestValidationError):
    return error_response(
        request,
        "VALIDATION_ERROR",
        "Request validation failed",
        422,
        {"errors": exc.errors()},
    )


@app.exception_handler(HTTPException)
async def handle_http_exception(request: Request, exc: HTTPException):
    return error_response(
        request,
        f"HTTP_{exc.status_code}",
        str(exc.detail),
        exc.status_code,
    )


@app.exception_handler(Exception)
async def handle_unexpected_error(request: Request, exc: Exception):
    logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
    return error_response(
        request,
        "INTERNAL_ERROR",
        "An unexpected internal error occurred",
        500,
    )


# Register all routers
app.include_router(ops_routes.router)
app.include_router(auth_routes.router)
app.include_router(orders_routes.router)
app.include_router(riders_routes.router)
app.include_router(payments_routes.router)
app.include_router(support_routes.router)
app.include_router(eval_routes.router)


@app.get("/", include_in_schema=False)
def root():
    return {
        "service": "Tomato Live API",
        "docs": "/docs",
        "health": "/api/health",
    }
