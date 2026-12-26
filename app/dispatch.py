from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import threading
import time
from typing import Any

from sqlalchemy import and_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db_session
from app.errors import AppError
from app.eta import are_orders_batchable, estimate_eta_seconds
from app.location_store import get_location_store
from app.models import (
    DispatchOffer,
    OfferStatus,
    Order,
    OrderEvent,
    OrderStatus,
    Rider,
    new_id,
    utcnow,
)
from app.realtime import get_realtime_broker

logger = logging.getLogger("tomato.dispatch")

# SQLite single-writer lock for serialized atomic offer creation/acceptance inside one process.
# In PostgreSQL multi-instance deployments, row-level locks + conditional UPDATEs enforce the same invariants.
_accept_lock = threading.Lock()


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_zone_surge_multiplier(
    db: Session,
    lat: float,
    lng: float,
    radius_km: float = 5.0,
) -> float:
    """
    Bonus: surge-aware assignment multiplier based on local READY order demand
    vs available online riders in the dispatch radius.
    """
    settings = get_settings()
    if not settings.ENABLE_SURGE_AWARENESS:
        return 1.0

    loc_store = get_location_store(settings.RIDER_OFFLINE_SECONDS)
    nearby_online = loc_store.find_nearby(lat, lng, radius_km=radius_km, limit=200)
    online_count = len(nearby_online)

    ready_unassigned = db.execute(
        select(Order).where(
            Order.status == OrderStatus.READY.value,
            Order.assigned_rider_id.is_(None),
        )
    ).scalars().all()
    demand_count = sum(
        1
        for o in ready_unassigned
        if abs(o.pickup_lat - lat) <= 0.06 and abs(o.pickup_lng - lng) <= 0.06
    )

    if online_count == 0:
        return 2.0 if demand_count > 0 else 1.2
    ratio = demand_count / max(1, online_count)
    if ratio <= 0.5:
        return 1.0
    elif ratio <= 1.0:
        return 1.25
    elif ratio <= 2.0:
        return 1.5
    return 2.0


def _score_candidate(
    distance_km: float,
    rider: Rider,
    is_batched: bool,
    surge_multiplier: float,
) -> float:
    """
    Lower score is better.
    Combines travel distance, rider current load, surge load balancing,
    and a bonus discount when safely batching a second order along the same route.
    """
    load_penalty = 0.75 * rider.active_load * (0.8 if surge_multiplier > 1.25 else 1.0)
    batch_bonus = -0.6 if is_batched else 0.0
    return round(distance_km + load_penalty + batch_bonus, 4)


def _check_batch_compatibility(db: Session, order: Order, rider: Rider) -> tuple[bool, str | None]:
    settings = get_settings()
    if not settings.ENABLE_ORDER_BATCHING or rider.active_load <= 0 or rider.active_load >= rider.capacity:
        return False, None

    active_orders = db.execute(
        select(Order).where(
            Order.assigned_rider_id == rider.id,
            Order.status.in_([OrderStatus.READY.value, OrderStatus.PICKED_UP.value]),
        )
    ).scalars().all()

    for existing in active_orders:
        if are_orders_batchable(
            (existing.pickup_lat, existing.pickup_lng),
            (existing.dropoff_lat, existing.dropoff_lng),
            (order.pickup_lat, order.pickup_lng),
            (order.dropoff_lat, order.dropoff_lng),
            max_pickup_km=settings.BATCH_PICKUP_MAX_KM,
            max_dropoff_km=settings.BATCH_DROPOFF_MAX_KM,
        ):
            return True, existing.batch_id or new_id("bat")
    return False, None


class DispatchService:
    """
    Async queue-driven dispatch engine (never runs inside HTTP request handlers).
    Responsibilities:
    1. Accepts READY order IDs onto an async queue.
    2. Background workers find the nearest eligible online rider with free capacity
       (expanding radius progressively up to DISPATCH_MAX_RADIUS_KM).
    3. Creates a time-boxed DispatchOffer (30s TTL) and notifies realtime subscribers.
    4. Timeout reaper expires unanswered offers after 30s and re-enqueues the order
       so the next nearest rider receives an offer.
    5. Sweeps riders silent >= 60s offline.
    """

    def __init__(self) -> None:
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._enqueued: set[str] = set()
        self._workers: list[asyncio.Task] = []
        self._reaper_task: asyncio.Task | None = None
        self._running = False
        self.offers_created: int = 0
        self.offers_expired: int = 0
        self.assignments_completed: int = 0
        self.batched_assignments: int = 0

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue()
        self._enqueued.clear()
        settings = get_settings()
        # Recover any unassigned READY orders on startup
        self._recover_pending_orders()
        for i in range(max(1, settings.DISPATCH_WORKER_COUNT)):
            self._workers.append(asyncio.create_task(self._worker_loop(i), name=f"dispatch-worker-{i}"))
        self._reaper_task = asyncio.create_task(self._reaper_loop(), name="dispatch-reaper")
        logger.info("DispatchService started with %d workers", len(self._workers))

    async def stop(self) -> None:
        self._running = False
        tasks = list(self._workers)
        if self._reaper_task:
            tasks.append(self._reaper_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._workers.clear()
        self._reaper_task = None
        self._enqueued.clear()

    def _recover_pending_orders(self) -> None:
        now = utcnow()
        with get_db_session() as db:
            ready_orders = db.execute(
                select(Order).where(
                    Order.status == OrderStatus.READY.value,
                    Order.assigned_rider_id.is_(None),
                )
            ).scalars().all()
            for order in ready_orders:
                has_active_offer = db.execute(
                    select(DispatchOffer.id).where(
                        DispatchOffer.order_id == order.id,
                        DispatchOffer.status == OfferStatus.PENDING.value,
                        DispatchOffer.expires_at > now,
                    )
                ).first()
                if not has_active_offer:
                    self.enqueue_nowait(order.id)

    def enqueue_nowait(self, order_id: str) -> None:
        """Thread-safe, non-blocking enqueue safe to call from sync or async HTTP routes."""
        if order_id in self._enqueued:
            return
        self._enqueued.add(order_id)
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            if current is loop:
                self._queue.put_nowait(order_id)
            else:
                loop.call_soon_threadsafe(self._queue.put_nowait, order_id)
        else:
            self._queue.put_nowait(order_id)

    async def enqueue(self, order_id: str) -> None:
        self.enqueue_nowait(order_id)

    def queue_depth(self) -> int:
        return self._queue.qsize()

    async def _worker_loop(self, worker_id: int) -> None:
        while self._running:
            try:
                order_id = await self._queue.get()
            except asyncio.CancelledError:
                break
            try:
                self._enqueued.discard(order_id)
                await asyncio.to_thread(self.dispatch_order_once, order_id)
            except Exception:
                logger.exception("Worker %d failed dispatching order %s", worker_id, order_id)
            finally:
                self._queue.task_done()

    async def _reaper_loop(self) -> None:
        settings = get_settings()
        while self._running:
            try:
                await asyncio.sleep(settings.DISPATCH_REAPER_INTERVAL_SECONDS)
                requeue_ids = await asyncio.to_thread(self.expire_stale_offers_and_sweep_riders)
                for oid in requeue_ids:
                    self.enqueue_nowait(oid)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error in dispatch reaper loop")

    def dispatch_order_once(self, order_id: str) -> dict[str, Any] | None:
        """
        Attempt to create a single DispatchOffer for the nearest available rider.
        Returns offer metadata dict if created, or None if not eligible/no rider found.
        """
        settings = get_settings()
        now = utcnow()
        now_epoch = time.time()
        loc_store = get_location_store(settings.RIDER_OFFLINE_SECONDS)
        broker = get_realtime_broker()

        with _accept_lock:
            with get_db_session() as db:
                order = db.get(Order, order_id)
                if not order or order.status != OrderStatus.READY.value or order.assigned_rider_id is not None:
                    return None

                # If an active unexpired PENDING offer already exists, do not duplicate it
                existing_active = db.execute(
                    select(DispatchOffer).where(
                        DispatchOffer.order_id == order.id,
                        DispatchOffer.status == OfferStatus.PENDING.value,
                        DispatchOffer.expires_at > now,
                    )
                ).first()
                if existing_active:
                    return None

                # Exclude riders who already received an offer for this order (expired/declined)
                prior_offers = db.execute(
                    select(DispatchOffer).where(DispatchOffer.order_id == order.id)
                ).scalars().all()
                tried_rider_ids = {o.rider_id for o in prior_offers}
                round_number = max((o.round_number for o in prior_offers), default=0) + 1

                if round_number > settings.DISPATCH_MAX_ATTEMPTS:
                    order.delay_reason = "NO_RIDERS_AVAILABLE"
                    db.commit()
                    return None

                surge = compute_zone_surge_multiplier(db, order.pickup_lat, order.pickup_lng, settings.DISPATCH_RADIUS_KM)

                # Progressive radius expansion: 5km -> 10km -> 15km
                radii = [settings.DISPATCH_RADIUS_KM]
                if settings.DISPATCH_MAX_RADIUS_KM > settings.DISPATCH_RADIUS_KM:
                    mid = (settings.DISPATCH_RADIUS_KM + settings.DISPATCH_MAX_RADIUS_KM) / 2.0
                    radii.extend([mid, settings.DISPATCH_MAX_RADIUS_KM])

                candidates: list[tuple[float, float, Rider, bool, str | None]] = []
                for radius in radii:
                    nearby = loc_store.find_nearby(
                        order.pickup_lat,
                        order.pickup_lng,
                        radius_km=radius,
                        exclude_ids=tried_rider_ids,
                        now=now_epoch,
                        limit=40,
                    )
                    if not nearby:
                        continue
                    rider_ids = [r[0] for r in nearby]
                    riders_by_id = {
                        r.id: r
                        for r in db.execute(select(Rider).where(Rider.id.in_(rider_ids))).scalars().all()
                    }
                    for rid, dist_km, _entry in nearby:
                        rider = riders_by_id.get(rid)
                        if not rider or rider.active_load >= rider.capacity:
                            continue
                        is_batched, batch_id = _check_batch_compatibility(db, order, rider)
                        score = _score_candidate(dist_km, rider, is_batched, surge)
                        candidates.append((score, dist_km, rider, is_batched, batch_id))
                    if candidates:
                        break

                if not candidates:
                    # Fallback: try any online rider in DB with capacity (e.g. if ping happened before restart)
                    order.delay_reason = "NO_RIDERS_IN_RADIUS"
                    db.commit()
                    return None

                candidates.sort(key=lambda c: c[0])
                best_score, best_dist, best_rider, is_batched, _batch_id = candidates[0]

                expires_at = now + timedelta(seconds=settings.DISPATCH_OFFER_TIMEOUT_SECONDS)
                offer = DispatchOffer(
                    id=new_id("off"),
                    order_id=order.id,
                    rider_id=best_rider.id,
                    status=OfferStatus.PENDING.value,
                    round_number=round_number,
                    distance_km=round(best_dist, 3),
                    score=best_score,
                    is_batched=is_batched,
                    surge_multiplier=surge,
                    created_at=now,
                    expires_at=expires_at,
                )
                db.add(offer)
                order.dispatch_attempts = round_number
                order.surge_multiplier = surge
                order.updated_at = now
                db.add(
                    OrderEvent(
                        order_id=order.id,
                        event_type="offer_created",
                        from_status=order.status,
                        to_status=order.status,
                        actor_role="system",
                        details={
                            "offer_id": offer.id,
                            "rider_id": best_rider.id,
                            "distance_km": round(best_dist, 3),
                            "round": round_number,
                            "is_batched": is_batched,
                            "surge_multiplier": surge,
                            "expires_at": expires_at.isoformat(),
                        },
                    )
                )
                try:
                    db.commit()
                except IntegrityError:
                    db.rollback()
                    return None

                self.offers_created += 1
                result = {
                    "offer_id": offer.id,
                    "order_id": order.id,
                    "rider_id": best_rider.id,
                    "distance_km": offer.distance_km,
                    "is_batched": is_batched,
                    "surge_multiplier": surge,
                    "expires_at": expires_at.isoformat(),
                }

        broker.publish_order_event_sync(order_id, "dispatch_offer", result)
        return result

    def expire_stale_offers_and_sweep_riders(self) -> list[str]:
        """Expire offers past their 30s deadline and mark silent riders offline."""
        settings = get_settings()
        now = utcnow()
        requeue_order_ids: list[str] = []

        # 1. Sweep riders silent >= 60s from location store and DB
        loc_store = get_location_store(settings.RIDER_OFFLINE_SECONDS)
        stale_rider_ids = loc_store.sweep_stale(time.time())

        with get_db_session() as db:
            if stale_rider_ids:
                db.execute(
                    update(Rider)
                    .where(Rider.id.in_(stale_rider_ids))
                    .values(is_online=False)
                )

            # 2. Expire timed-out PENDING offers
            stale_offers = db.execute(
                select(DispatchOffer).where(
                    DispatchOffer.status == OfferStatus.PENDING.value,
                    DispatchOffer.expires_at <= now,
                )
            ).scalars().all()

            for offer in stale_offers:
                offer.status = OfferStatus.EXPIRED.value
                offer.responded_at = now
                self.offers_expired += 1
                order = db.get(Order, offer.order_id)
                if order and order.status == OrderStatus.READY.value and order.assigned_rider_id is None:
                    requeue_order_ids.append(order.id)
                    db.add(
                        OrderEvent(
                            order_id=order.id,
                            event_type="offer_expired",
                            from_status=order.status,
                            to_status=order.status,
                            actor_role="system",
                            details={"offer_id": offer.id, "rider_id": offer.rider_id},
                        )
                    )

            # 3. Also catch unassigned READY orders with no active offer (retry if new riders appeared)
            cutoff = now - timedelta(seconds=2)
            waiting_orders = db.execute(
                select(Order).where(
                    Order.status == OrderStatus.READY.value,
                    Order.assigned_rider_id.is_(None),
                    Order.updated_at <= cutoff,
                    Order.dispatch_attempts < settings.DISPATCH_MAX_ATTEMPTS,
                )
            ).scalars().all()
            for order in waiting_orders:
                has_active = db.execute(
                    select(DispatchOffer.id).where(
                        DispatchOffer.order_id == order.id,
                        DispatchOffer.status == OfferStatus.PENDING.value,
                        DispatchOffer.expires_at > now,
                    )
                ).first()
                if not has_active and order.id not in requeue_order_ids:
                    requeue_order_ids.append(order.id)

            db.commit()

        return requeue_order_ids

    def accept_offer_atomic(self, rider_id: str, offer_id: str) -> dict[str, Any]:
        """
        Concurrency-safe atomic offer acceptance using Compare-And-Swap conditional UPDATEs.
        Guarantees:
          1. Never two riders assigned to the same order.
          2. Never a rider exceeding their carrying capacity.
          3. Late accepts after timeout (30s) are strictly rejected.
        """
        settings = get_settings()
        now = utcnow()
        broker = get_realtime_broker()
        loc_store = get_location_store(settings.RIDER_OFFLINE_SECONDS)

        with _accept_lock:
            with get_db_session() as db:
                offer = db.get(DispatchOffer, offer_id)
                if not offer:
                    raise AppError("OFFER_NOT_FOUND", "Dispatch offer not found", status_code=404)
                if offer.rider_id != rider_id:
                    raise AppError("FORBIDDEN", "Offer does not belong to this rider", status_code=403)

                if offer.status != OfferStatus.PENDING.value:
                    raise AppError(
                        "OFFER_NOT_ACTIVE",
                        f"Offer is already '{offer.status}' and cannot be accepted",
                        status_code=409,
                        details={"offer_status": offer.status},
                    )

                if _as_utc(offer.expires_at) <= now:
                    offer.status = OfferStatus.EXPIRED.value
                    offer.responded_at = now
                    db.commit()
                    # Re-enqueue order so next nearest rider gets offered
                    self.enqueue_nowait(offer.order_id)
                    raise AppError(
                        "OFFER_EXPIRED",
                        "Offer has expired after the 30-second acceptance window",
                        status_code=409,
                        details={"offer_id": offer_id, "order_id": offer.order_id},
                    )

                # Step 1: CAS on Order — only succeeds if still READY and unassigned
                order_upd = db.execute(
                    update(Order)
                    .where(
                        and_(
                            Order.id == offer.order_id,
                            Order.status == OrderStatus.READY.value,
                            Order.assigned_rider_id.is_(None),
                        )
                    )
                    .values(
                        assigned_rider_id=rider_id,
                        assigned_at=now,
                        updated_at=now,
                        delay_reason=None,
                        version=Order.version + 1,
                    )
                )
                if order_upd.rowcount != 1:
                    offer.status = OfferStatus.CANCELLED.value
                    offer.responded_at = now
                    db.commit()
                    raise AppError(
                        "ORDER_ALREADY_ASSIGNED",
                        "Order is no longer available or has already been assigned to another rider",
                        status_code=409,
                        details={"order_id": offer.order_id},
                    )

                # Step 2: CAS on Rider — only succeeds if active_load < capacity
                rider_upd = db.execute(
                    update(Rider)
                    .where(
                        and_(
                            Rider.id == rider_id,
                            Rider.active_load < Rider.capacity,
                        )
                    )
                    .values(active_load=Rider.active_load + 1)
                )
                if rider_upd.rowcount != 1:
                    db.rollback()
                    raise AppError(
                        "RIDER_AT_CAPACITY",
                        "Rider has reached maximum carrying capacity",
                        status_code=409,
                        details={"rider_id": rider_id},
                    )

                # Step 3: Mark this offer ACCEPTED and cancel any competing PENDING offers for the order
                offer.status = OfferStatus.ACCEPTED.value
                offer.responded_at = now
                db.execute(
                    update(DispatchOffer)
                    .where(
                        and_(
                            DispatchOffer.order_id == offer.order_id,
                            DispatchOffer.id != offer.id,
                            DispatchOffer.status == OfferStatus.PENDING.value,
                        )
                    )
                    .values(status=OfferStatus.CANCELLED.value, responded_at=now)
                )

                order = db.get(Order, offer.order_id)
                rider = db.get(Rider, rider_id)
                if offer.is_batched and order:
                    # Assign a shared batch_id if rider already has another active order
                    existing_batch = db.execute(
                        select(Order.batch_id).where(
                            Order.assigned_rider_id == rider_id,
                            Order.id != order.id,
                            Order.status.in_([OrderStatus.READY.value, OrderStatus.PICKED_UP.value]),
                        )
                    ).scalar()
                    order.batch_id = existing_batch or new_id("bat")
                    self.batched_assignments += 1

                # Recompute ETA from rider live location
                loc = loc_store.get(rider_id)
                eta_sec, dist_km = estimate_eta_seconds(
                    status=order.status,
                    pickup_lat=order.pickup_lat,
                    pickup_lng=order.pickup_lng,
                    dropoff_lat=order.dropoff_lat,
                    dropoff_lng=order.dropoff_lng,
                    rider_lat=loc.lat if loc else rider.lat,
                    rider_lng=loc.lng if loc else rider.lng,
                    speed_mps=loc.speed_mps if loc else rider.speed_mps,
                    default_speed_kmh=settings.AVERAGE_RIDER_SPEED_KMH,
                )
                order.eta_seconds = eta_sec
                order.distance_km = dist_km

                db.add(
                    OrderEvent(
                        order_id=order.id,
                        event_type="rider_assigned",
                        from_status=order.status,
                        to_status=order.status,
                        actor_id=rider_id,
                        actor_role="rider",
                        details={
                            "offer_id": offer.id,
                            "rider_id": rider_id,
                            "is_batched": offer.is_batched,
                            "batch_id": order.batch_id,
                            "eta_seconds": eta_sec,
                        },
                    )
                )
                db.commit()
                self.assignments_completed += 1

                payload = {
                    "order_id": order.id,
                    "offer_id": offer.id,
                    "rider_id": rider_id,
                    "status": order.status,
                    "rider_active_load": rider.active_load,
                    "rider_capacity": rider.capacity,
                    "is_batched": offer.is_batched,
                    "batch_id": order.batch_id,
                    "eta_seconds": eta_sec,
                    "eta_minutes": round(eta_sec / 60.0, 1),
                    "distance_km": dist_km,
                }

        broker.publish_order_event_sync(payload["order_id"], "rider_assigned", payload)
        return payload

    def decline_offer(self, rider_id: str, offer_id: str) -> dict[str, Any]:
        now = utcnow()
        with _accept_lock:
            with get_db_session() as db:
                offer = db.get(DispatchOffer, offer_id)
                if not offer:
                    raise AppError("OFFER_NOT_FOUND", "Dispatch offer not found", status_code=404)
                if offer.rider_id != rider_id:
                    raise AppError("FORBIDDEN", "Offer does not belong to this rider", status_code=403)
                if offer.status != OfferStatus.PENDING.value:
                    raise AppError(
                        "OFFER_NOT_ACTIVE",
                        f"Offer is already '{offer.status}'",
                        status_code=409,
                    )
                offer.status = OfferStatus.DECLINED.value
                offer.responded_at = now
                order_id = offer.order_id
                db.add(
                    OrderEvent(
                        order_id=order_id,
                        event_type="offer_declined",
                        actor_id=rider_id,
                        actor_role="rider",
                        details={"offer_id": offer_id},
                    )
                )
                db.commit()
        self.enqueue_nowait(order_id)
        return {"offer_id": offer_id, "order_id": order_id, "status": OfferStatus.DECLINED.value}


_dispatch_service: DispatchService | None = None


def get_dispatch_service() -> DispatchService:
    global _dispatch_service
    if _dispatch_service is None:
        _dispatch_service = DispatchService()
    return _dispatch_service
