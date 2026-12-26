from __future__ import annotations

import math
import time
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.auth import create_access_token, hash_password
from app.config import get_settings
from app.database import get_db
from app.errors import AppError
from app.location_store import get_location_store
from app.models import Restaurant, Rider, Role, User, new_id, utcnow
from app.schemas import EvalActorsRequest

router = APIRouter(prefix="/api/eval", tags=["Eval Hooks"])


@router.post("/actors")
def create_eval_actors(
    payload: EvalActorsRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Exact automated evaluation hook. Enabled via ENABLE_EVAL_HOOKS=true.
    Creates riders, restaurants, and customers near `payload.near` and returns their IDs and JWT tokens.
    """
    settings = get_settings()
    if not settings.ENABLE_EVAL_HOOKS:
        raise AppError("NOT_FOUND", "Eval hooks are disabled on this deployment", status_code=404)

    base_lat = payload.near.lat
    base_lng = payload.near.lng
    now_dt = utcnow()
    now_ts = time.time()
    loc_store = get_location_store(settings.RIDER_OFFLINE_SECONDS)
    dummy_pw_hash = hash_password("eval-actor-pass")

    riders_out: list[dict[str, Any]] = []
    restaurants_out: list[dict[str, Any]] = []
    customers_out: list[dict[str, Any]] = []

    for i in range(payload.riders):
        # Spread riders in a tiny ring around `near` (~0.1-1.2 km)
        angle = (2.0 * math.pi * i) / max(1, payload.riders)
        dist_deg = 0.001 + (i % 6) * 0.0018
        r_lat = base_lat + math.sin(angle) * dist_deg
        r_lng = base_lng + math.cos(angle) * dist_deg

        uid = new_id("usr")
        rid = new_id("rid")
        user = User(
            id=uid,
            email=f"{uid}@eval.tomato.local",
            name=f"Eval Rider {i + 1}",
            role=Role.RIDER.value,
            password_hash=dummy_pw_hash,
        )
        rider = Rider(
            id=rid,
            user_id=uid,
            name=user.name,
            capacity=payload.rider_capacity,
            active_load=0,
            is_online=True,
            lat=r_lat,
            lng=r_lng,
            last_seen_at=now_dt,
        )
        db.add(user)
        db.flush()
        db.add(rider)
        loc_store.update_location(rid, r_lat, r_lng, timestamp=now_ts)
        token = create_access_token(uid, Role.RIDER.value, extra={"rider_id": rid})
        riders_out.append({"id": rid, "token": token, "capacity": payload.rider_capacity})

    for i in range(payload.restaurants):
        angle = (2.0 * math.pi * i) / max(1, payload.restaurants)
        r_lat = base_lat + math.sin(angle) * 0.0005
        r_lng = base_lng + math.cos(angle) * 0.0005

        uid = new_id("usr")
        rest_id = new_id("rest")
        user = User(
            id=uid,
            email=f"{uid}@eval.tomato.local",
            name=f"Eval Restaurant {i + 1}",
            role=Role.RESTAURANT.value,
            password_hash=dummy_pw_hash,
        )
        rest = Restaurant(
            id=rest_id,
            owner_user_id=uid,
            name=f"Eval Kitchen {i + 1}",
            lat=r_lat,
            lng=r_lng,
        )
        db.add(user)
        db.flush()
        db.add(rest)
        token = create_access_token(uid, Role.RESTAURANT.value, extra={"restaurant_id": rest_id})
        restaurants_out.append({"id": rest_id, "token": token})

    for i in range(payload.customers):
        uid = new_id("usr")
        user = User(
            id=uid,
            email=f"{uid}@eval.tomato.local",
            name=f"Eval Customer {i + 1}",
            role=Role.CUSTOMER.value,
            password_hash=dummy_pw_hash,
        )
        db.add(user)
        token = create_access_token(uid, Role.CUSTOMER.value)
        customers_out.append({"id": uid, "token": token})

    db.commit()
    return {
        "riders": riders_out,
        "restaurants": restaurants_out,
        "customers": customers_out,
    }
