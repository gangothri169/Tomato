from __future__ import annotations

import asyncio
from collections import defaultdict
import json
from typing import Any


class RealtimeBroker:
    """
    Lightweight in-process Pub/Sub broker backing SSE and WebSocket live order tracking.
    Each subscribed client gets a bounded asyncio.Queue so a slow consumer never blocks
    location ingestion or dispatch workers.
    """

    def __init__(self) -> None:
        self._order_subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)
        self._lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self.events_published: int = 0

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    async def subscribe_order(self, order_id: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        async with self._lock:
            self._order_subscribers[order_id].add(queue)
        return queue

    async def unsubscribe_order(self, order_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        async with self._lock:
            subs = self._order_subscribers.get(order_id)
            if subs is not None:
                subs.discard(queue)
                if not subs:
                    self._order_subscribers.pop(order_id, None)

    async def publish_order_event(self, order_id: str, event_type: str, data: dict[str, Any]) -> None:
        message = {"event": event_type, "data": data}
        self.events_published += 1
        async with self._lock:
            subs = list(self._order_subscribers.get(order_id, ()))
        for queue in subs:
            if queue.full():
                try:
                    queue.get_nowait()  # drop oldest frame for slow consumer
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                pass

    def publish_order_event_sync(self, order_id: str, event_type: str, data: dict[str, Any]) -> None:
        """Thread-safe publish helper callable from sync or async FastAPI routes."""
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            if current is loop:
                loop.create_task(self.publish_order_event(order_id, event_type, data))
            else:
                loop.call_soon_threadsafe(
                    lambda: loop.create_task(self.publish_order_event(order_id, event_type, data))
                )
        else:
            try:
                running = asyncio.get_running_loop()
                running.create_task(self.publish_order_event(order_id, event_type, data))
            except RuntimeError:
                pass

    def subscriber_count(self) -> int:
        return sum(len(v) for v in self._order_subscribers.values())


def format_sse(event: str, data: dict[str, Any]) -> str:
    payload = json.dumps(data, default=str)
    return f"event: {event}\ndata: {payload}\n\n"


_broker: RealtimeBroker | None = None


def get_realtime_broker() -> RealtimeBroker:
    global _broker
    if _broker is None:
        _broker = RealtimeBroker()
    return _broker
