from __future__ import annotations

from collections import Counter
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.ai_support import tool_classify_delay_reason
from app.config import get_settings
from app.database import get_db
from app.dispatch import compute_zone_surge_multiplier, get_dispatch_service
from app.location_store import get_location_store
from app.models import Order, OrderStatus, Rider
from app.realtime import get_realtime_broker

router = APIRouter(prefix="/api", tags=["Ops & Health"])


@router.get("/health")
def health() -> dict[str, Any]:
    settings = get_settings()
    loc_store = get_location_store(settings.RIDER_OFFLINE_SECONDS)
    dispatch = get_dispatch_service()
    broker = get_realtime_broker()
    return {
        "status": "ok",
        "service": "tomato-live",
        "online_riders": loc_store.online_count(),
        "dispatch_queue_depth": dispatch.queue_depth(),
        "realtime_subscribers": broker.subscriber_count(),
        "features": {
            "eval_hooks": settings.ENABLE_EVAL_HOOKS,
            "order_batching": settings.ENABLE_ORDER_BATCHING,
            "surge_awareness": settings.ENABLE_SURGE_AWARENESS,
            "rate_limiting": settings.ENABLE_RATE_LIMITING,
        },
    }


@router.get("/metrics")
def metrics(db: Session = Depends(get_db)) -> dict[str, Any]:
    settings = get_settings()
    loc_store = get_location_store(settings.RIDER_OFFLINE_SECONDS)
    dispatch = get_dispatch_service()
    broker = get_realtime_broker()

    status_counts = dict(
        db.execute(select(Order.status, func.count(Order.id)).group_by(Order.status)).all()
    )
    total_riders = db.execute(select(func.count(Rider.id))).scalar() or 0
    over_capacity = db.execute(
        select(func.count(Rider.id)).where(Rider.active_load > Rider.capacity)
    ).scalar() or 0

    return {
        "orders_by_status": status_counts,
        "total_riders": total_riders,
        "online_riders": loc_store.online_count(),
        "total_location_pings": loc_store.total_pings,
        "over_capacity_riders": over_capacity,
        "dispatch": {
            "queue_depth": dispatch.queue_depth(),
            "offers_created": dispatch.offers_created,
            "offers_expired": dispatch.offers_expired,
            "assignments_completed": dispatch.assignments_completed,
            "batched_assignments": dispatch.batched_assignments,
        },
        "realtime": {
            "subscribers": broker.subscriber_count(),
            "events_published": broker.events_published,
        },
    }


@router.get("/ops/delays")
def ops_delays(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Classify delay reasons across all active (non-terminal) orders for ops."""
    active_orders = db.execute(
        select(Order).where(
            Order.status.notin_([OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value])
        )
    ).scalars().all()
    counts: Counter[str] = Counter()
    samples: list[dict[str, Any]] = []
    for order in active_orders[:100]:
        diag = tool_classify_delay_reason(db, order.id)
        counts[diag["category"]] += 1
        if diag["severity"] in {"medium", "high"}:
            samples.append({"order_id": order.id, "status": order.status, **diag})
    return {
        "active_orders_scanned": len(active_orders),
        "by_category": dict(counts),
        "alerts": samples[:25],
    }


@router.get("/ops/surge")
def ops_surge(
    lat: float = Query(default=12.9716, ge=-90.0, le=90.0),
    lng: float = Query(default=77.5946, ge=-180.0, le=180.0),
    radius_km: float = Query(default=5.0, ge=0.5, le=25.0),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    multiplier = compute_zone_surge_multiplier(db, lat, lng, radius_km=radius_km)
    loc_store = get_location_store(get_settings().RIDER_OFFLINE_SECONDS)
    online_nearby = len(loc_store.find_nearby(lat, lng, radius_km=radius_km, limit=500))
    return {
        "location": {"lat": lat, "lng": lng},
        "radius_km": radius_km,
        "surge_multiplier": multiplier,
        "online_riders_nearby": online_nearby,
    }
