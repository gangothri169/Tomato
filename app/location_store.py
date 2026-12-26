from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import math
import threading
import time
from typing import Iterable

from app.eta import haversine_km

# Grid-based spatial index (cell ~1.1 km at equator for 0.01 deg).
# Gives O(1) location writes and O(k) radius queries over nearby cells only,
# avoiding O(N) full-fleet scans on every dispatch cycle.
CELL_DEG = 0.01


@dataclass
class RiderLocationEntry:
    rider_id: str
    lat: float
    lng: float
    heading: float | None
    speed_mps: float | None
    updated_at: float  # epoch seconds
    cell: tuple[int, int]


def _cell_for(lat: float, lng: float) -> tuple[int, int]:
    return (int(math.floor(lat / CELL_DEG)), int(math.floor(lng / CELL_DEG)))


class RiderLocationStore:
    """
    High-frequency rider location store optimized for 5s pings at city scale.
    - In-memory spatial grid index (O(1) write, O(k) radius query).
    - Tracks last_seen epoch and automatically treats riders silent >= offline_seconds as offline.
    - Thread-safe with a lightweight lock; swap-in compatible with Redis GEO in multi-node deploys.
    """

    def __init__(self, offline_seconds: int = 60) -> None:
        self._offline_seconds = offline_seconds
        self._lock = threading.RLock()
        self._entries: dict[str, RiderLocationEntry] = {}
        self._cells: dict[tuple[int, int], set[str]] = defaultdict(set)
        self.total_pings: int = 0

    def update_location(
        self,
        rider_id: str,
        lat: float,
        lng: float,
        heading: float | None = None,
        speed_mps: float | None = None,
        timestamp: float | None = None,
    ) -> RiderLocationEntry:
        now = timestamp if timestamp is not None else time.time()
        new_cell = _cell_for(lat, lng)
        with self._lock:
            existing = self._entries.get(rider_id)
            if existing is not None and existing.cell != new_cell:
                old_bucket = self._cells.get(existing.cell)
                if old_bucket is not None:
                    old_bucket.discard(rider_id)
                    if not old_bucket:
                        self._cells.pop(existing.cell, None)
            entry = RiderLocationEntry(
                rider_id=rider_id,
                lat=lat,
                lng=lng,
                heading=heading,
                speed_mps=speed_mps,
                updated_at=now,
                cell=new_cell,
            )
            self._entries[rider_id] = entry
            self._cells[new_cell].add(rider_id)
            self.total_pings += 1
            return entry

    def get(self, rider_id: str) -> RiderLocationEntry | None:
        with self._lock:
            return self._entries.get(rider_id)

    def is_online(self, rider_id: str, now: float | None = None) -> bool:
        ref = now if now is not None else time.time()
        with self._lock:
            entry = self._entries.get(rider_id)
            if entry is None:
                return False
            return (ref - entry.updated_at) < self._offline_seconds

    def find_nearby(
        self,
        lat: float,
        lng: float,
        radius_km: float,
        exclude_ids: Iterable[str] | None = None,
        now: float | None = None,
        limit: int = 50,
    ) -> list[tuple[str, float, RiderLocationEntry]]:
        """Return online riders within radius_km sorted by ascending distance."""
        ref = now if now is not None else time.time()
        excluded = set(exclude_ids or ())
        # Degrees latitude/longitude covering radius_km
        lat_delta = radius_km / 110.574
        cos_lat = max(0.01, math.cos(math.radians(lat)))
        lng_delta = radius_km / (111.320 * cos_lat)

        min_cx = int(math.floor((lat - lat_delta) / CELL_DEG))
        max_cx = int(math.floor((lat + lat_delta) / CELL_DEG))
        min_cy = int(math.floor((lng - lng_delta) / CELL_DEG))
        max_cy = int(math.floor((lng + lng_delta) / CELL_DEG))

        results: list[tuple[str, float, RiderLocationEntry]] = []
        with self._lock:
            for cx in range(min_cx, max_cx + 1):
                for cy in range(min_cy, max_cy + 1):
                    bucket = self._cells.get((cx, cy))
                    if not bucket:
                        continue
                    for rider_id in bucket:
                        if rider_id in excluded:
                            continue
                        entry = self._entries.get(rider_id)
                        if entry is None:
                            continue
                        if (ref - entry.updated_at) >= self._offline_seconds:
                            continue
                        dist = haversine_km(lat, lng, entry.lat, entry.lng)
                        if dist <= radius_km:
                            results.append((rider_id, dist, entry))

        results.sort(key=lambda item: item[1])
        return results[:limit]

    def sweep_stale(self, now: float | None = None) -> list[str]:
        """Remove riders silent >= offline_seconds from spatial cells and return their IDs."""
        ref = now if now is not None else time.time()
        stale_ids: list[str] = []
        with self._lock:
            for rider_id, entry in list(self._entries.items()):
                if (ref - entry.updated_at) >= self._offline_seconds:
                    stale_ids.append(rider_id)
                    bucket = self._cells.get(entry.cell)
                    if bucket is not None:
                        bucket.discard(rider_id)
                        if not bucket:
                            self._cells.pop(entry.cell, None)
                    self._entries.pop(rider_id, None)
        return stale_ids

    def online_count(self, now: float | None = None) -> int:
        ref = now if now is not None else time.time()
        with self._lock:
            return sum(
                1 for entry in self._entries.values() if (ref - entry.updated_at) < self._offline_seconds
            )

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._cells.clear()
            self.total_pings = 0


_location_store: RiderLocationStore | None = None


def get_location_store(offline_seconds: int = 60) -> RiderLocationStore:
    global _location_store
    if _location_store is None:
        _location_store = RiderLocationStore(offline_seconds=offline_seconds)
    return _location_store
