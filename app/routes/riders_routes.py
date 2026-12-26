from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import AuthContext, get_current_auth
from app.config import get_settings
from app.database import get_db
from app.dispatch import get_dispatch_service
from app.errors import AppError
from app.eta import estimate_eta_seconds
from app.location_store import get_location_store
from app.models import DispatchOffer, OfferStatus, Order, OrderStatus, Rider, Role, utcnow
from app.realtime import get_realtime_broker
from app.schemas import RiderLocationRequest

router = APIRouter(prefix="/api/riders", tags=["Riders"])


def _verify_rider_access(auth: AuthContext, rider_id: str) -> None:
    if auth.is_admin:
        return
    if auth.role == Role.RIDER.value and auth.rider_id == rider_id:
        return
    raise AppError("FORBIDDEN", "Not permitted to act on behalf of this rider", status_code=403)


@router.post("/{rider_id}/location")
def update_rider_location(
    rider_id: str,
    payload: RiderLocationRequest,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    _verify_rider_access(auth, rider_id)
    rider = db.get(Rider, rider_id)
    if not rider:
        raise AppError("RIDER_NOT_FOUND", f"Rider '{rider_id}' not found", status_code=404)

    settings = get_settings()
    now_dt = utcnow()
    now_ts = time.time()

    # Fast O(1) spatial grid write
    loc_store = get_location_store(settings.RIDER_OFFLINE_SECONDS)
    loc_store.update_location(
        rider_id=rider_id,
        lat=payload.lat,
        lng=payload.lng,
        heading=payload.heading,
        speed_mps=payload.speed_mps,
        timestamp=now_ts,
    )

    # Persist snapshot to DB only when transitioning online or every 15s (reduces write contention at scale)
    prev_seen = rider.last_seen_at
    should_persist_rider = (
        not rider.is_online
        or prev_seen is None
        or (now_dt.timestamp() - prev_seen.replace(tzinfo=now_dt.tzinfo).timestamp()) >= 15.0
    )
    if should_persist_rider:
        rider.lat = payload.lat
        rider.lng = payload.lng
        rider.heading = payload.heading
        rider.speed_mps = payload.speed_mps
        rider.is_online = True
        rider.last_seen_at = now_dt

    # Fan-out live rider location & recalculated ETA to any active orders assigned to this rider
    active_orders = db.execute(
        select(Order).where(
            Order.assigned_rider_id == rider_id,
            Order.status.in_([OrderStatus.READY.value, OrderStatus.PICKED_UP.value]),
        )
    ).scalars().all()

    broker = get_realtime_broker()
    eta_updates = []
    for order in active_orders:
        eta_sec, dist_km = estimate_eta_seconds(
            status=order.status,
            pickup_lat=order.pickup_lat,
            pickup_lng=order.pickup_lng,
            dropoff_lat=order.dropoff_lat,
            dropoff_lng=order.dropoff_lng,
            rider_lat=payload.lat,
            rider_lng=payload.lng,
            speed_mps=payload.speed_mps,
            default_speed_kmh=settings.AVERAGE_RIDER_SPEED_KMH,
        )
        order.eta_seconds = eta_sec
        order.distance_km = dist_km
        event_data = {
            "order_id": order.id,
            "rider_id": rider_id,
            "status": order.status,
            "lat": payload.lat,
            "lng": payload.lng,
            "heading": payload.heading,
            "speed_mps": payload.speed_mps,
            "eta_seconds": eta_sec,
            "eta_minutes": round(eta_sec / 60.0, 1),
            "distance_km": dist_km,
            "updated_at": now_dt.isoformat(),
        }
        eta_updates.append(event_data)
        broker.publish_order_event_sync(order.id, "rider_location", event_data)

    if should_persist_rider or eta_updates:
        db.commit()
    return {
        "rider_id": rider_id,
        "lat": payload.lat,
        "lng": payload.lng,
        "online": True,
        "active_orders_updated": len(eta_updates),
        "updated_at": now_dt.isoformat(),
    }


@router.get("/{rider_id}/offers")
def get_rider_offers(
    rider_id: str,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Exact test hook: returns {"offers": [{"offer_id", "order_id", ...}]} for pending offers."""
    _verify_rider_access(auth, rider_id)
    now = utcnow()
    offers = db.execute(
        select(DispatchOffer).where(
            DispatchOffer.rider_id == rider_id,
            DispatchOffer.status == OfferStatus.PENDING.value,
            DispatchOffer.expires_at > now,
        ).order_by(DispatchOffer.created_at.asc())
    ).scalars().all()

    return {
        "offers": [
            {
                "offer_id": offer.id,
                "order_id": offer.order_id,
                "distance_km": offer.distance_km,
                "is_batched": offer.is_batched,
                "surge_multiplier": offer.surge_multiplier,
                "expires_at": offer.expires_at.isoformat(),
            }
            for offer in offers
        ]
    }


@router.post("/{rider_id}/offers/{offer_id}/accept")
def accept_offer(
    rider_id: str,
    offer_id: str,
    auth: AuthContext = Depends(get_current_auth),
) -> dict[str, Any]:
    _verify_rider_access(auth, rider_id)
    return get_dispatch_service().accept_offer_atomic(rider_id=rider_id, offer_id=offer_id)


@router.post("/{rider_id}/offers/{offer_id}/decline")
def decline_offer(
    rider_id: str,
    offer_id: str,
    auth: AuthContext = Depends(get_current_auth),
) -> dict[str, Any]:
    _verify_rider_access(auth, rider_id)
    return get_dispatch_service().decline_offer(rider_id=rider_id, offer_id=offer_id)
