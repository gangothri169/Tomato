from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.eta import estimate_eta_seconds
from app.location_store import get_location_store
from app.models import DispatchOffer, Order, OrderEvent, OrderStatus, Rider

logger = logging.getLogger("tomato.ai_support")


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def tool_get_order_status(db: Session, order_id: str) -> dict[str, Any]:
    order = db.get(Order, order_id)
    if not order:
        return {"found": False, "order_id": order_id}
    return {
        "found": True,
        "order_id": order.id,
        "status": order.status,
        "payment_status": order.payment_status,
        "total": order.total,
        "assigned_rider_id": order.assigned_rider_id,
        "eta_seconds": order.eta_seconds,
        "distance_km": order.distance_km,
        "dispatch_attempts": order.dispatch_attempts,
        "batch_id": order.batch_id,
        "delay_reason": order.delay_reason,
    }


def tool_get_order_timeline(db: Session, order_id: str) -> dict[str, Any]:
    events = db.execute(
        select(OrderEvent)
        .where(OrderEvent.order_id == order_id)
        .order_by(OrderEvent.created_at.asc())
    ).scalars().all()
    return {
        "order_id": order_id,
        "event_count": len(events),
        "events": [
            {
                "event_type": e.event_type,
                "from_status": e.from_status,
                "to_status": e.to_status,
                "created_at": e.created_at.isoformat(),
                "details": e.details,
            }
            for e in events[-15:]
        ],
    }


def tool_get_rider_location_and_eta(db: Session, order_id: str) -> dict[str, Any]:
    settings = get_settings()
    order = db.get(Order, order_id)
    if not order or not order.assigned_rider_id:
        return {"assigned": False, "order_id": order_id}
    rider = db.get(Rider, order.assigned_rider_id)
    loc_store = get_location_store(settings.RIDER_OFFLINE_SECONDS)
    loc = loc_store.get(order.assigned_rider_id)
    rider_lat = loc.lat if loc else (rider.lat if rider else None)
    rider_lng = loc.lng if loc else (rider.lng if rider else None)
    speed_mps = loc.speed_mps if loc else (rider.speed_mps if rider else None)
    is_online = loc_store.is_online(order.assigned_rider_id) if rider else False

    eta_sec, dist_km = estimate_eta_seconds(
        status=order.status,
        pickup_lat=order.pickup_lat,
        pickup_lng=order.pickup_lng,
        dropoff_lat=order.dropoff_lat,
        dropoff_lng=order.dropoff_lng,
        rider_lat=rider_lat,
        rider_lng=rider_lng,
        speed_mps=speed_mps,
        default_speed_kmh=settings.AVERAGE_RIDER_SPEED_KMH,
    )
    return {
        "assigned": True,
        "rider_id": order.assigned_rider_id,
        "rider_name": rider.name if rider else None,
        "rider_online": is_online,
        "rider_lat": rider_lat,
        "rider_lng": rider_lng,
        "eta_seconds": eta_sec,
        "eta_minutes": round(eta_sec / 60.0, 1),
        "distance_km": dist_km,
    }


def tool_classify_delay_reason(db: Session, order_id: str) -> dict[str, Any]:
    """
    Classify the real operational delay reason using order timestamps, payment status,
    dispatch offers, and rider telemetry.
    """
    order = db.get(Order, order_id)
    if not order:
        return {"category": "ORDER_NOT_FOUND", "severity": "unknown", "explanation": "Order does not exist."}

    now = datetime.now(timezone.utc)
    created = _as_utc(order.created_at) or now
    accepted = _as_utc(order.accepted_at)
    ready = _as_utc(order.ready_at)
    assigned = _as_utc(order.assigned_at)
    picked_up = _as_utc(order.picked_up_at)

    if order.status == OrderStatus.DELIVERED.value:
        return {"category": "ON_TIME_DELIVERED", "severity": "none", "explanation": "Order has already been delivered."}
    if order.status == OrderStatus.CANCELLED.value:
        return {
            "category": "ORDER_CANCELLED",
            "severity": "info",
            "explanation": order.cancel_reason or "Order was cancelled.",
        }

    # Check payment delay
    if order.status == OrderStatus.PLACED.value and order.payment_status != "PAID":
        wait_min = round((now - created).total_seconds() / 60.0, 1)
        return {
            "category": "PAYMENT_PENDING",
            "severity": "medium" if wait_min > 3 else "low",
            "explanation": f"Waiting for payment confirmation ({wait_min} min since order placement).",
        }

    # Check restaurant confirmation delay
    if order.status == OrderStatus.PLACED.value and order.payment_status == "PAID":
        wait_min = round((now - created).total_seconds() / 60.0, 1)
        return {
            "category": "RESTAURANT_CONFIRMATION_DELAY",
            "severity": "high" if wait_min > 5 else "low",
            "explanation": f"Payment succeeded, waiting for restaurant to accept ({wait_min} min).",
        }

    # Check kitchen preparation delay
    if order.status == OrderStatus.ACCEPTED.value:
        prep_min = round((now - (accepted or created)).total_seconds() / 60.0, 1)
        is_late = prep_min > order.estimated_prep_minutes
        return {
            "category": "KITCHEN_PREP_DELAY" if is_late else "PREPARING_ON_TRACK",
            "severity": "high" if is_late else "none",
            "explanation": (
                f"Kitchen has been preparing for {prep_min} min "
                f"(estimated {order.estimated_prep_minutes} min)."
            ),
        }

    # Check dispatch / rider shortage delay
    if order.status == OrderStatus.READY.value and not order.assigned_rider_id:
        wait_min = round((now - (ready or created)).total_seconds() / 60.0, 1)
        expired_count = len(
            db.execute(
                select(DispatchOffer.id).where(
                    DispatchOffer.order_id == order.id,
                    DispatchOffer.status == "EXPIRED",
                )
            ).all()
        )
        category = "RIDER_OFFER_TIMEOUTS" if expired_count > 0 else "RIDER_SHORTAGE"
        return {
            "category": category,
            "severity": "high" if wait_min > 3 else "medium",
            "explanation": (
                f"Order is READY and awaiting a rider for {wait_min} min "
                f"(dispatch attempts: {order.dispatch_attempts}, expired offers: {expired_count})."
            ),
        }

    # Rider assigned, waiting for pickup
    if order.status == OrderStatus.READY.value and order.assigned_rider_id:
        wait_min = round((now - (assigned or ready or created)).total_seconds() / 60.0, 1)
        return {
            "category": "RIDER_EN_ROUTE_TO_PICKUP" if wait_min <= 8 else "PICKUP_DELAY",
            "severity": "medium" if wait_min > 8 else "none",
            "explanation": f"Rider {order.assigned_rider_id} is assigned and heading to the restaurant ({wait_min} min).",
        }

    # In transit
    if order.status == OrderStatus.PICKED_UP.value:
        transit_min = round((now - (picked_up or created)).total_seconds() / 60.0, 1)
        if order.batch_id:
            return {
                "category": "BATCHED_ROUTE_TRANSIT",
                "severity": "low" if transit_min > 15 else "none",
                "explanation": f"Order is in transit as part of batched route {order.batch_id} ({transit_min} min elapsed).",
            }
        return {
            "category": "TRAFFIC_OR_TRANSIT_DELAY" if transit_min > 20 else "IN_TRANSIT_ON_TRACK",
            "severity": "medium" if transit_min > 20 else "none",
            "explanation": f"Rider is delivering your order ({transit_min} min since pickup).",
        }

    return {"category": "UNKNOWN", "severity": "low", "explanation": f"Order is in status {order.status}."}


def _build_deterministic_answer(
    question: str,
    status_info: dict[str, Any],
    rider_info: dict[str, Any],
    delay_info: dict[str, Any],
) -> str:
    if not status_info.get("found"):
        return f"I could not find an order with ID '{status_info.get('order_id')}'. Please double-check the order ID."

    oid = status_info["order_id"]
    status = status_info["status"]
    q_low = question.lower()

    if "late" in q_low or "delay" in q_low or "why" in q_low or "slow" in q_low:
        return (
            f"Order {oid} is currently {status}. "
            f"Delay diagnosis [{delay_info['category']}]: {delay_info['explanation']}"
        )

    parts = [f"Order {oid} is currently {status} (payment: {status_info['payment_status']})."]
    if rider_info.get("assigned"):
        online_txt = "online" if rider_info.get("rider_online") else "temporarily offline"
        parts.append(
            f"Rider {rider_info['rider_id']} ({online_txt}) is assigned. "
            f"Estimated arrival: {rider_info['eta_minutes']} min ({rider_info['distance_km']} km away)."
        )
    elif status == OrderStatus.READY.value:
        parts.append("We are actively dispatching the nearest available rider to pick up your order.")
    elif status == OrderStatus.PLACED.value and status_info["payment_status"] != "PAID":
        parts.append("Waiting for payment confirmation before the restaurant can accept it.")

    return " ".join(parts)


async def _try_openai_answer(
    question: str,
    tool_bundle: dict[str, Any],
) -> str | None:
    settings = get_settings()
    if not settings.OPENAI_API_KEY:
        return None
    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {settings.OPENAI_API_KEY}"},
                json={
                    "model": settings.OPENAI_MODEL,
                    "temperature": 0.1,
                    "messages": [
                        {
                            "role": "system",
                            "content": (
                                "You are Tomato Live customer support. Answer concisely and ONLY using the "
                                "provided verified tool outputs. NEVER invent or guess order statuses, ETAs, "
                                "or rider details. Always mention the exact order status from get_order_status."
                            ),
                        },
                        {
                            "role": "user",
                            "content": f"Question: {question}\n\nVerified Tool Outputs:\n{json.dumps(tool_bundle, default=str)}",
                        },
                    ],
                },
            )
            if resp.status_code == 200:
                return resp.json()["choices"][0]["message"]["content"].strip()
    except Exception as exc:
        logger.warning("OpenAI support fallback triggered: %s", exc)
    return None


async def _try_gemini_answer(
    question: str,
    tool_bundle: dict[str, Any],
) -> str | None:
    settings = get_settings()
    if not settings.GEMINI_API_KEY:
        return None
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{settings.GEMINI_MODEL}:generateContent"
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.post(
                url,
                params={"key": settings.GEMINI_API_KEY},
                json={
                    "contents": [
                        {
                            "parts": [
                                {
                                    "text": (
                                        "You are Tomato Live customer support. Answer concisely and ONLY using the "
                                        "verified tool outputs below. Never invent or guess any status, ETA, or rider.\n\n"
                                        f"Question: {question}\n\nTool Outputs:\n{json.dumps(tool_bundle, default=str)}"
                                    )
                                }
                            ]
                        }
                    ],
                    "generationConfig": {"temperature": 0.1},
                },
            )
            if resp.status_code == 200:
                data = resp.json()
                return data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception as exc:
        logger.warning("Gemini support fallback triggered: %s", exc)
    return None


async def answer_support_question(
    db: Session,
    question: str,
    order_id: str,
) -> dict[str, Any]:
    """
    Execute grounded tool calls against live database & location store,
    classify delay reason for ops, and answer strictly from tool data.
    """
    status_info = tool_get_order_status(db, order_id)
    timeline_info = tool_get_order_timeline(db, order_id) if status_info.get("found") else {"events": []}
    rider_info = tool_get_rider_location_and_eta(db, order_id) if status_info.get("found") else {"assigned": False}
    delay_info = tool_classify_delay_reason(db, order_id)

    # Persist delay classification on order for ops dashboard visibility
    if status_info.get("found"):
        order = db.get(Order, order_id)
        if order and delay_info.get("category") not in {"ON_TIME_DELIVERED", "PREPARING_ON_TRACK", "IN_TRANSIT_ON_TRACK"}:
            order.delay_reason = delay_info["category"]
            db.commit()

    tool_bundle = {
        "get_order_status": status_info,
        "get_order_timeline": timeline_info,
        "get_rider_location_and_eta": rider_info,
        "classify_delay_reason": delay_info,
    }
    tools_used = list(tool_bundle.keys())

    provider = "deterministic"
    answer: str | None = None

    if status_info.get("found"):
        answer = await _try_gemini_answer(question, tool_bundle)
        if answer:
            provider = "gemini"
        else:
            answer = await _try_openai_answer(question, tool_bundle)
            if answer:
                provider = "openai"

    if not answer:
        answer = _build_deterministic_answer(question, status_info, rider_info, delay_info)

    return {
        "answer": answer,
        "order_id": order_id,
        "order_status": status_info.get("status"),
        "payment_status": status_info.get("payment_status"),
        "delay_classification": delay_info,
        "tools_used": tools_used,
        "grounded": True,
        "provider": provider,
    }
