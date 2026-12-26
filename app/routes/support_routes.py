from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai_support import answer_support_question
from app.auth import AuthContext, get_current_auth
from app.database import get_db
from app.errors import AppError
from app.models import Order, Role
from app.schemas import SupportAskRequest

router = APIRouter(prefix="/api/support", tags=["AI Support"])

_ORDER_ID_RE = re.compile(r"(ord_[a-zA-Z0-9]+)")


@router.post("/ask")
async def support_ask(
    payload: SupportAskRequest,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Grounded AI support endpoint. Answers questions like 'where is my order?'
    and 'why is it late?' strictly from real DB/location tool calls.
    """
    order_id = payload.order_id
    if not order_id:
        match = _ORDER_ID_RE.search(payload.question)
        if match:
            order_id = match.group(1)

    if not order_id:
        # Infer latest order for the authenticated customer
        if auth.role == Role.CUSTOMER.value:
            latest = db.execute(
                select(Order)
                .where(Order.customer_id == auth.user_id)
                .order_by(Order.created_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            if latest:
                order_id = latest.id

    if not order_id:
        raise AppError(
            "ORDER_ID_REQUIRED",
            "Please provide an order_id (or mention it in your question) so I can look up real order data.",
            status_code=400,
        )

    order = db.get(Order, order_id)
    if order and not auth.is_admin:
        if auth.role == Role.CUSTOMER.value and order.customer_id != auth.user_id:
            raise AppError("FORBIDDEN", "You can only ask support about your own orders", status_code=403)
        if auth.role == Role.RESTAURANT.value and order.restaurant_id != auth.restaurant_id:
            raise AppError("FORBIDDEN", "Order belongs to another restaurant", status_code=403)

    return await answer_support_question(db=db, question=payload.question, order_id=order_id)
