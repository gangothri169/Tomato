from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

from fastapi import APIRouter, Depends, Header, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.auth import AuthContext, decode_access_token, get_current_auth
from app.config import get_settings
from app.database import get_db, get_db_session
from app.dispatch import get_dispatch_service
from app.errors import AppError
from app.eta import estimate_eta_seconds
from app.location_store import get_location_store
from app.models import (
    DispatchOffer,
    IdempotencyKey,
    OfferStatus,
    Order,
    OrderEvent,
    OrderStatus,
    PaymentStatus,
    Restaurant,
    Rider,
    Role,
    new_id,
    utcnow,
)
from app.realtime import format_sse, get_realtime_broker
from app.schemas import CreateOrderRequest, UpdateOrderStatusRequest
from app.state_machine import validate_transition

router = APIRouter(tags=["Orders"])


def serialize_order(db: Session, order: Order, include_timeline: bool = False) -> dict[str, Any]:
    settings = get_settings()
    loc_store = get_location_store(settings.RIDER_OFFLINE_SECONDS)
    rider_location = None
    speed_mps = None
    if order.assigned_rider_id:
        loc = loc_store.get(order.assigned_rider_id)
        if loc:
            rider_location = {"lat": loc.lat, "lng": loc.lng, "heading": loc.heading, "online": loc_store.is_online(order.assigned_rider_id)}
            speed_mps = loc.speed_mps
        else:
            rider = db.get(Rider, order.assigned_rider_id)
            if rider and rider.lat is not None and rider.lng is not None:
                rider_location = {"lat": rider.lat, "lng": rider.lng, "heading": rider.heading, "online": False}
                speed_mps = rider.speed_mps

    eta_sec, dist_km = estimate_eta_seconds(
        status=order.status,
        pickup_lat=order.pickup_lat,
        pickup_lng=order.pickup_lng,
        dropoff_lat=order.dropoff_lat,
        dropoff_lng=order.dropoff_lng,
        rider_lat=rider_location["lat"] if rider_location else None,
        rider_lng=rider_location["lng"] if rider_location else None,
        speed_mps=speed_mps,
        default_speed_kmh=settings.AVERAGE_RIDER_SPEED_KMH,
    )

    payload: dict[str, Any] = {
        "id": order.id,
        "status": order.status,
        "payment_status": order.payment_status,
        "total": round(float(order.total), 2),
        "currency": order.currency,
        "customer_id": order.customer_id,
        "restaurant_id": order.restaurant_id,
        "assigned_rider_id": order.assigned_rider_id,
        "batch_id": order.batch_id,
        "items": order.items,
        "pickup": {"lat": order.pickup_lat, "lng": order.pickup_lng},
        "dropoff": {"lat": order.dropoff_lat, "lng": order.dropoff_lng},
        "surge_multiplier": order.surge_multiplier,
        "eta_seconds": eta_sec,
        "eta_minutes": round(eta_sec / 60.0, 1),
        "distance_km": dist_km,
        "rider_location": rider_location,
        "delay_reason": order.delay_reason,
        "dispatch_attempts": order.dispatch_attempts,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "updated_at": order.updated_at.isoformat() if order.updated_at else None,
        "accepted_at": order.accepted_at.isoformat() if order.accepted_at else None,
        "ready_at": order.ready_at.isoformat() if order.ready_at else None,
        "assigned_at": order.assigned_at.isoformat() if order.assigned_at else None,
        "picked_up_at": order.picked_up_at.isoformat() if order.picked_up_at else None,
        "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
    }
    if include_timeline:
        events = db.execute(
            select(OrderEvent)
            .where(OrderEvent.order_id == order.id)
            .order_by(OrderEvent.created_at.asc())
        ).scalars().all()
        payload["timeline"] = [
            {
                "event_type": e.event_type,
                "from_status": e.from_status,
                "to_status": e.to_status,
                "actor_role": e.actor_role,
                "details": e.details,
                "created_at": e.created_at.isoformat(),
            }
            for e in events
        ]
    return payload


def _can_view_order(auth: AuthContext, order: Order) -> bool:
    if auth.is_admin:
        return True
    if auth.role == Role.CUSTOMER.value and order.customer_id == auth.user_id:
        return True
    if auth.role == Role.RESTAURANT.value and order.restaurant_id == auth.restaurant_id:
        return True
    if auth.role == Role.RIDER.value and order.assigned_rider_id == auth.rider_id:
        return True
    return False


@router.post("/api/orders", status_code=201)
def create_order(
    payload: CreateOrderRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    if auth.role not in {Role.CUSTOMER.value, Role.ADMIN.value}:
        raise AppError("FORBIDDEN", "Only customers or admins can place orders", status_code=403)

    if not idempotency_key or not idempotency_key.strip():
        raise AppError(
            "MISSING_IDEMPOTENCY_KEY",
            "Header 'Idempotency-Key' is required for order creation",
            status_code=400,
        )

    idem_key = idempotency_key.strip()
    canonical = json.dumps(payload.model_dump(mode="json"), sort_keys=True)
    req_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    existing_idem = db.execute(
        select(IdempotencyKey).where(
            IdempotencyKey.key == idem_key,
            IdempotencyKey.user_id == auth.user_id,
            IdempotencyKey.endpoint == "POST /api/orders",
        )
    ).scalar_one_or_none()
    if existing_idem:
        return JSONResponse(
            status_code=existing_idem.status_code,
            content=existing_idem.response_body,
            headers={"X-Idempotent-Replay": "true"},
        )

    # Resolve restaurant
    restaurant: Restaurant | None = None
    if payload.restaurant_id:
        restaurant = db.get(Restaurant, payload.restaurant_id)
        if not restaurant:
            raise AppError("RESTAURANT_NOT_FOUND", f"Restaurant '{payload.restaurant_id}' not found", status_code=404)
    else:
        restaurant = db.execute(select(Restaurant).limit(1)).scalar_one_or_none()
        if not restaurant:
            raise AppError("RESTAURANT_REQUIRED", "No restaurant specified and none exist yet", status_code=400)

    # Resolve pickup & dropoff coordinates cleanly across flexible request shapes
    pickup_lat = (
        payload.pickup.lat if payload.pickup
        else payload.pickup_lat if payload.pickup_lat is not None
        else restaurant.lat
    )
    pickup_lng = (
        payload.pickup.lng if payload.pickup
        else payload.pickup_lng if payload.pickup_lng is not None
        else restaurant.lng
    )
    dropoff_lat = (
        payload.dropoff.lat if payload.dropoff
        else payload.delivery_location.lat if payload.delivery_location
        else payload.delivery_lat if payload.delivery_lat is not None
        else restaurant.lat + 0.015
    )
    dropoff_lng = (
        payload.dropoff.lng if payload.dropoff
        else payload.delivery_location.lng if payload.delivery_location
        else payload.delivery_lng if payload.delivery_lng is not None
        else restaurant.lng + 0.015
    )

    # Calculate total safely
    computed_total = 0.0
    for item in payload.items:
        qty = float(item.get("quantity", item.get("qty", 1)) or 1)
        price = float(item.get("price", item.get("unit_price", 0.0)) or 0.0)
        computed_total += qty * price

    total = (
        payload.total if payload.total is not None
        else payload.amount if payload.amount is not None
        else computed_total if computed_total > 0
        else 250.0
    )

    settings = get_settings()
    eta_sec, dist_km = estimate_eta_seconds(
        status=OrderStatus.PLACED.value,
        pickup_lat=pickup_lat,
        pickup_lng=pickup_lng,
        dropoff_lat=dropoff_lat,
        dropoff_lng=dropoff_lng,
        default_speed_kmh=settings.AVERAGE_RIDER_SPEED_KMH,
        prep_minutes_remaining=payload.estimated_prep_minutes or restaurant.prep_time_minutes,
    )

    now = utcnow()
    order = Order(
        id=new_id("ord"),
        customer_id=auth.user_id,
        restaurant_id=restaurant.id,
        status=OrderStatus.PLACED.value,
        payment_status=PaymentStatus.PENDING.value,
        total=round(float(total), 2),
        currency=payload.currency,
        items=payload.items,
        pickup_lat=pickup_lat,
        pickup_lng=pickup_lng,
        dropoff_lat=dropoff_lat,
        dropoff_lng=dropoff_lng,
        estimated_prep_minutes=payload.estimated_prep_minutes or restaurant.prep_time_minutes,
        eta_seconds=eta_sec,
        distance_km=dist_km,
        created_at=now,
        updated_at=now,
    )
    db.add(order)
    db.flush()
    db.add(
        OrderEvent(
            order_id=order.id,
            event_type="order_placed",
            from_status=None,
            to_status=OrderStatus.PLACED.value,
            actor_id=auth.user_id,
            actor_role=auth.role,
            details={"total": order.total, "restaurant_id": restaurant.id},
        )
    )

    response_body = serialize_order(db, order)
    db.add(
        IdempotencyKey(
            key=idem_key,
            user_id=auth.user_id,
            endpoint="POST /api/orders",
            request_hash=req_hash,
            status_code=201,
            response_body=response_body,
        )
    )
    db.commit()
    return response_body


@router.get("/api/orders/{order_id}")
def get_order(
    order_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    order = db.get(Order, order_id)
    if not order:
        raise AppError("ORDER_NOT_FOUND", f"Order '{order_id}' not found", status_code=404)
    if not _can_view_order(auth, order):
        raise AppError("FORBIDDEN", "Not permitted to view this order", status_code=403)
    return serialize_order(db, order, include_timeline=True)


@router.post("/api/orders/{order_id}/status")
def update_order_status(
    order_id: str,
    payload: UpdateOrderStatusRequest,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    order = db.get(Order, order_id)
    if not order:
        raise AppError("ORDER_NOT_FOUND", f"Order '{order_id}' not found", status_code=404)

    target = payload.status

    # Verify actor ownership for non-admin roles
    if not auth.is_admin:
        if auth.role == Role.RESTAURANT.value and order.restaurant_id != auth.restaurant_id:
            raise AppError("FORBIDDEN", "Order belongs to a different restaurant", status_code=403)
        if auth.role == Role.RIDER.value and order.assigned_rider_id != auth.rider_id:
            raise AppError("FORBIDDEN", "Only the assigned rider can update delivery status", status_code=403)
        if auth.role == Role.CUSTOMER.value and order.customer_id != auth.user_id:
            raise AppError("FORBIDDEN", "Order belongs to a different customer", status_code=403)

    validate_transition(
        current_status=order.status,
        target_status=target,
        payment_status=order.payment_status,
        actor_role=auth.role,
    )

    prev_status = order.status
    now = utcnow()
    order.status = target
    order.updated_at = now
    order.version += 1

    if target == OrderStatus.ACCEPTED.value:
        order.accepted_at = now
    elif target == OrderStatus.READY.value:
        order.ready_at = now
    elif target == OrderStatus.PICKED_UP.value:
        order.picked_up_at = now
    elif target == OrderStatus.DELIVERED.value:
        order.delivered_at = now
        order.eta_seconds = 0
        order.distance_km = 0.0
        # Decrement rider active_load safely (never below 0)
        if order.assigned_rider_id:
            db.execute(
                update(Rider)
                .where(Rider.id == order.assigned_rider_id, Rider.active_load > 0)
                .values(active_load=Rider.active_load - 1)
            )
    elif target == OrderStatus.CANCELLED.value:
        order.cancelled_at = now
        order.cancel_reason = payload.reason
        if order.assigned_rider_id:
            db.execute(
                update(Rider)
                .where(Rider.id == order.assigned_rider_id, Rider.active_load > 0)
                .values(active_load=Rider.active_load - 1)
            )
        # Cancel any pending dispatch offers
        db.execute(
            update(DispatchOffer)
            .where(
                DispatchOffer.order_id == order.id,
                DispatchOffer.status == OfferStatus.PENDING.value,
            )
            .values(status=OfferStatus.CANCELLED.value, responded_at=now)
        )

    db.add(
        OrderEvent(
            order_id=order.id,
            event_type="status_changed",
            from_status=prev_status,
            to_status=target,
            actor_id=auth.user_id,
            actor_role=auth.role,
            details={"reason": payload.reason} if payload.reason else {},
        )
    )
    db.commit()

    response_data = serialize_order(db, order)

    # Async enqueue dispatch when order becomes READY (never dispatch synchronously inside HTTP request)
    if target == OrderStatus.READY.value and order.assigned_rider_id is None:
        get_dispatch_service().enqueue_nowait(order.id)

    get_realtime_broker().publish_order_event_sync(
        order.id,
        "status_update",
        {
            "order_id": order.id,
            "from_status": prev_status,
            "status": target,
            "eta_seconds": response_data["eta_seconds"],
            "eta_minutes": response_data["eta_minutes"],
            "assigned_rider_id": order.assigned_rider_id,
            "updated_at": now.isoformat(),
        },
    )
    return response_data


@router.get("/api/orders/{order_id}/track")
async def track_order_sse(
    order_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    order = db.get(Order, order_id)
    if not order:
        raise AppError("ORDER_NOT_FOUND", f"Order '{order_id}' not found", status_code=404)
    if not _can_view_order(auth, order):
        raise AppError("FORBIDDEN", "Not permitted to track this order", status_code=403)

    initial_snapshot = serialize_order(db, order)
    broker = get_realtime_broker()

    async def event_stream():
        queue = await broker.subscribe_order(order_id)
        try:
            yield format_sse("snapshot", initial_snapshot)
            while True:
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield format_sse(msg["event"], msg["data"])
                except asyncio.TimeoutError:
                    yield format_sse("heartbeat", {"order_id": order_id, "ts": utcnow().isoformat()})
        except asyncio.CancelledError:
            pass
        finally:
            await broker.unsubscribe_order(order_id, queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.websocket("/ws/orders/{order_id}/track")
async def track_order_ws(websocket: WebSocket, order_id: str):
    token = websocket.query_params.get("token")
    if not token:
        auth_header = websocket.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
    if not token:
        await websocket.close(code=4401)
        return

    try:
        claims = decode_access_token(token)
        auth = AuthContext(
            user_id=claims["sub"],
            role=claims["role"],
            rider_id=claims.get("rider_id"),
            restaurant_id=claims.get("restaurant_id"),
            claims=claims,
        )
    except AppError:
        await websocket.close(code=4401)
        return

    with get_db_session() as db:
        order = db.get(Order, order_id)
        if not order or not _can_view_order(auth, order):
            await websocket.close(code=4403)
            return
        initial_snapshot = serialize_order(db, order)

    await websocket.accept()
    broker = get_realtime_broker()
    queue = await broker.subscribe_order(order_id)
    try:
        await websocket.send_json({"event": "snapshot", "data": initial_snapshot})
        while True:
            try:
                msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                await websocket.send_json(msg)
            except asyncio.TimeoutError:
                await websocket.send_json({"event": "heartbeat", "data": {"order_id": order_id}})
    except WebSocketDisconnect:
        pass
    finally:
        await broker.unsubscribe_order(order_id, queue)
