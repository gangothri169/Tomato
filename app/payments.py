from __future__ import annotations

import hashlib
import hmac
import time

from app.errors import AppError


def compute_webhook_signature(secret: str, timestamp: int | str, raw_body: bytes) -> str:
    """Compute hex HMAC-SHA256(secret, "<t>.<raw body>")."""
    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    return hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()


def verify_webhook_signature(
    secret: str,
    header_value: str | None,
    raw_body: bytes,
    tolerance_seconds: int = 300,
    now: int | None = None,
) -> int:
    """
    Verify X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>.
    Returns the verified unix timestamp, or raises AppError(401).
    """
    if not header_value:
        raise AppError("MISSING_SIGNATURE", "Missing X-Signature header", status_code=401)

    parts: dict[str, str] = {}
    for item in header_value.split(","):
        if "=" not in item:
            continue
        k, v = item.split("=", 1)
        parts[k.strip()] = v.strip()

    t_str = parts.get("t")
    v1_sig = parts.get("v1")
    if not t_str or not v1_sig:
        raise AppError(
            "INVALID_SIGNATURE_FORMAT",
            "X-Signature must be in format: t=<unix seconds>,v1=<hex>",
            status_code=401,
        )

    try:
        ts = int(t_str)
    except ValueError:
        raise AppError("INVALID_SIGNATURE_TIMESTAMP", "Signature timestamp must be integer unix seconds", status_code=401)

    current_ts = now if now is not None else int(time.time())
    if abs(current_ts - ts) > tolerance_seconds:
        raise AppError(
            "SIGNATURE_EXPIRED",
            "Webhook signature timestamp is outside the allowed replay window",
            status_code=401,
            details={"tolerance_seconds": tolerance_seconds, "age_seconds": current_ts - ts},
        )

    expected = compute_webhook_signature(secret, ts, raw_body)
    if not hmac.compare_digest(expected.lower(), v1_sig.lower()):
        raise AppError("INVALID_SIGNATURE", "Webhook HMAC signature verification failed", status_code=401)

    return ts
