from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.errors import AppError
from app.models import Order, OrderEvent, PaymentEvent, PaymentStatus, utcnow
from app.payments import verify_webhook_signature
from app.realtime import get_realtime_broker

router = APIRouter(prefix="/api/payments", tags=["Payments"])


@router.post("/webhook")
async def payment_webhook(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Exact test hook for payment webhook:
      Body: {"id": "...", "type": "payment.succeeded", "data": {"order_id": "...", "amount": ...}}
      Header: X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>
    Verifies HMAC signature + replay tolerance, processes idempotently.
    """
    settings = get_settings()
    raw_body = await request.body()

    # 1. Verify HMAC-SHA256 signature & replay window
    verify_webhook_signature(
        secret=settings.PAYMENT_WEBHOOK_SECRET,
        header_value=x_signature,
        raw_body=raw_body,
        tolerance_seconds=settings.PAYMENT_WEBHOOK_TOLERANCE_SECONDS,
    )

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise AppError("INVALID_JSON", "Webhook body must be valid JSON", status_code=400)

    event_id = payload.get("id")
    event_type = payload.get("type")
    data = payload.get("data") or {}
    order_id = data.get("order_id")
    amount = float(data.get("amount", 0.0) or 0.0)

    if not event_id or not event_type or not order_id:
        raise AppError(
            "INVALID_WEBHOOK_PAYLOAD",
            "Webhook payload must include 'id', 'type', and 'data.order_id'",
            status_code=400,
        )

    # 2. Idempotency check on provider event id
    existing = db.get(PaymentEvent, str(event_id))
    if existing:
        return {
            "received": True,
            "idempotent_replay": True,
            "event_id": existing.id,
            "order_id": existing.order_id,
            "type": existing.event_type,
        }

    order = db.get(Order, str(order_id))
    if not order:
        raise AppError("ORDER_NOT_FOUND", f"Order '{order_id}' not found", status_code=404)

    payment_event = PaymentEvent(
        id=str(event_id),
        order_id=order.id,
        event_type=str(event_type),
        amount=amount,
        signature_header=x_signature or "",
        payload=payload,
        processed_at=utcnow(),
    )
    db.add(payment_event)

    if event_type == "payment.succeeded":
        order.payment_status = PaymentStatus.PAID.value
        order.updated_at = utcnow()
        db.add(
            OrderEvent(
                order_id=order.id,
                event_type="payment_succeeded",
                from_status=order.status,
                to_status=order.status,
                actor_role="payment_provider",
                details={"event_id": str(event_id), "amount": amount},
            )
        )
    elif event_type == "payment.failed":
        order.payment_status = PaymentStatus.FAILED.value
        order.updated_at = utcnow()
        db.add(
            OrderEvent(
                order_id=order.id,
                event_type="payment_failed",
                from_status=order.status,
                to_status=order.status,
                actor_role="payment_provider",
                details={"event_id": str(event_id), "amount": amount},
            )
        )

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return {
            "received": True,
            "idempotent_replay": True,
            "event_id": str(event_id),
            "order_id": order.id,
            "type": str(event_type),
        }

    get_realtime_broker().publish_order_event_sync(
        order.id,
        "payment_update",
        {
            "order_id": order.id,
            "payment_status": order.payment_status,
            "event_type": event_type,
            "amount": amount,
        },
    )

    return {
        "received": True,
        "idempotent_replay": False,
        "event_id": str(event_id),
        "order_id": order.id,
        "payment_status": order.payment_status,
        "type": str(event_type),
    }
