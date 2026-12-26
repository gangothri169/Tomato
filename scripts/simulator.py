"""
G2: Tomato Live Load Simulator
Creates 100 moving riders and 200 orders against a running Tomato Live server
and verifies ZERO double assignments and ZERO over-capacity riders.

Usage:
    python scripts/simulator.py --base-url http://127.0.0.1:8000 --riders 100 --orders 200
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import random
import time

import httpx


def sign_webhook(secret: str, raw_body: bytes) -> str:
    ts = int(time.time())
    sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


async def run_simulation(base_url: str, num_riders: int, num_orders: int, webhook_secret: str) -> None:
    t0 = time.time()
    print(f"Starting Tomato Live simulation against {base_url} ({num_riders} riders, {num_orders} orders)")

    async with httpx.AsyncClient(base_url=base_url, timeout=30.0, trust_env=False) as client:
        # 1. Seed actors via official eval hook
        resp = await client.post(
            "/api/eval/actors",
            json={
                "riders": num_riders,
                "restaurants": 5,
                "customers": 20,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
        resp.raise_for_status()
        actors = resp.json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]
        print(f"Seeded {len(riders)} riders, {len(restaurants)} restaurants, {len(customers)} customers")

        stop_event = asyncio.Event()
        accepted_orders: dict[str, str] = {}
        double_assignments = 0
        accept_lock = asyncio.Lock()

        async def rider_loop(idx: int, rider: dict):
            lat = 12.9716 + random.uniform(-0.015, 0.015)
            lng = 77.5946 + random.uniform(-0.015, 0.015)
            headers = {"Authorization": f"Bearer {rider['token']}"}
            while not stop_event.is_set():
                # Move rider slightly and ping location
                lat += random.uniform(-0.0004, 0.0004)
                lng += random.uniform(-0.0004, 0.0004)
                await client.post(
                    f"/api/riders/{rider['id']}/location",
                    headers=headers,
                    json={"lat": lat, "lng": lng, "speed_mps": 7.5},
                )
                # Poll offers and accept
                offers_resp = await client.get(f"/api/riders/{rider['id']}/offers", headers=headers)
                if offers_resp.status_code == 200:
                    for offer in offers_resp.json().get("offers", []):
                        acc = await client.post(
                            f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                            headers=headers,
                        )
                        if acc.status_code == 200:
                            oid = offer["order_id"]
                            async with accept_lock:
                                if oid in accepted_orders and accepted_orders[oid] != rider["id"]:
                                    nonlocal double_assignments
                                    double_assignments += 1
                                accepted_orders[oid] = rider["id"]
                            # Simulate quick pickup & delivery to free capacity
                            await client.post(f"/api/orders/{oid}/status", headers=headers, json={"status": "PICKED_UP"})
                            await client.post(f"/api/orders/{oid}/status", headers=headers, json={"status": "DELIVERED"})
                await asyncio.sleep(1.0)

        rider_tasks = [asyncio.create_task(rider_loop(i, r)) for i, r in enumerate(riders)]

        # 2. Place, pay, accept, and mark READY all orders concurrently in batches
        async def create_order_flow(i: int):
            cust = customers[i % len(customers)]
            rest = restaurants[i % len(restaurants)]
            r_resp = await client.post(
                "/api/orders",
                headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": f"sim-{int(t0)}-{i}"},
                json={
                    "restaurant_id": rest["id"],
                    "total": round(random.uniform(150.0, 900.0), 2),
                    "dropoff": {
                        "lat": 12.9716 + random.uniform(-0.02, 0.02),
                        "lng": 77.5946 + random.uniform(-0.02, 0.02),
                    },
                },
            )
            r_resp.raise_for_status()
            order_id = r_resp.json()["id"]

            body = json.dumps({
                "id": f"sim_evt_{int(t0)}_{i}",
                "type": "payment.succeeded",
                "data": {"order_id": order_id, "amount": r_resp.json()["total"]},
            }).encode("utf-8")
            await client.post(
                "/api/payments/webhook",
                content=body,
                headers={"Content-Type": "application/json", "X-Signature": sign_webhook(webhook_secret, body)},
            )
            await client.post(
                f"/api/orders/{order_id}/status",
                headers={"Authorization": f"Bearer {rest['token']}"},
                json={"status": "ACCEPTED"},
            )
            await client.post(
                f"/api/orders/{order_id}/status",
                headers={"Authorization": f"Bearer {rest['token']}"},
                json={"status": "READY"},
            )

        sem = asyncio.Semaphore(15)

        async def bounded_flow(i: int):
            async with sem:
                await create_order_flow(i)

        await asyncio.gather(*(bounded_flow(i) for i in range(num_orders)))
        print(f"All {num_orders} orders placed, paid, and marked READY in {time.time() - t0:.1f}s")

        # Wait up to 30s for dispatch & delivery completion
        wait_deadline = time.time() + 30.0
        while time.time() < wait_deadline and len(accepted_orders) < num_orders:
            await asyncio.sleep(0.5)

        stop_event.set()
        await asyncio.gather(*rider_tasks, return_exceptions=True)

        metrics = (await client.get("/api/metrics")).json()
        print("\n=== SIMULATION SUMMARY ===")
        print(f"Elapsed:                {time.time() - t0:.2f}s")
        print(f"Orders placed:          {num_orders}")
        print(f"Orders assigned:        {len(accepted_orders)}")
        print(f"Double assignments:     {double_assignments}")
        print(f"Over-capacity riders:   {metrics['over_capacity_riders']}")
        print(f"Batched assignments:    {metrics['dispatch']['batched_assignments']}")
        print(f"Total location pings:   {metrics['total_location_pings']}")
        print(f"Orders by status:       {metrics['orders_by_status']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--webhook-secret", default="whsec_aiopen_r2_test")
    args = parser.parse_args()
    asyncio.run(run_simulation(args.base_url, args.riders, args.orders, args.webhook_secret))
