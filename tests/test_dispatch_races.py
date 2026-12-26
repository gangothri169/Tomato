from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import time

from app.database import get_db_session
from app.dispatch import get_dispatch_service
from app.models import DispatchOffer, OfferStatus, Order, OrderStatus, Rider, new_id, utcnow
from tests.conftest import create_actors, place_and_pay_order


def test_parallel_accept_race_zero_double_assignment(client):
    """G1: Two riders racing to accept offers for the same order -> exactly ONE wins."""
    actors = create_actors(client, riders=2, restaurants=1, customers=1, capacity=2)
    rest = actors["restaurants"][0]
    cust_tok = actors["customers"][0]["token"]
    r1, r2 = actors["riders"][0], actors["riders"][1]

    order = place_and_pay_order(client, cust_tok, rest["id"], "race-1")
    client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "ACCEPTED"})
    client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "READY"})

    # Seed two competing PENDING offers for the same order (unique high round numbers to avoid racing with fast async worker)
    with get_db_session() as db:
        exp = utcnow() + timedelta(seconds=30)
        off1 = DispatchOffer(id=new_id("off"), order_id=order["id"], rider_id=r1["id"], status=OfferStatus.PENDING.value, round_number=101, expires_at=exp)
        off2 = DispatchOffer(id=new_id("off"), order_id=order["id"], rider_id=r2["id"], status=OfferStatus.PENDING.value, round_number=102, expires_at=exp)
        db.add_all([off1, off2])
        db.commit()
        off1_id, off2_id = off1.id, off2.id

    def do_accept(rider, offer_id):
        return client.post(
            f"/api/riders/{rider['id']}/offers/{offer_id}/accept",
            headers={"Authorization": f"Bearer {rider['token']}"},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_accept, r1, off1_id)
        f2 = pool.submit(do_accept, r2, off2_id)
        results = [f1.result(), f2.result()]

    statuses = sorted([r.status_code for r in results])
    assert statuses == [200, 409], f"Expected [200, 409], got {statuses}"

    with get_db_session() as db:
        o = db.get(Order, order["id"])
        assert o.assigned_rider_id in {r1["id"], r2["id"]}
        total_load = sum(db.get(Rider, r["id"]).active_load for r in (r1, r2))
        assert total_load == 1


def test_rider_capacity_never_exceeded_under_race(client):
    """G1: Rider with capacity=1 racing to accept 3 offers -> strictly 1 accepted."""
    actors = create_actors(client, riders=1, restaurants=1, customers=1, capacity=1)
    rest = actors["restaurants"][0]
    cust_tok = actors["customers"][0]["token"]
    rider = actors["riders"][0]

    offer_ids = []
    for i in range(3):
        order = place_and_pay_order(client, cust_tok, rest["id"], f"cap-{i}")
        client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "ACCEPTED"})
        client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "READY"})
        with get_db_session() as db:
            off = DispatchOffer(
                id=new_id("off"),
                order_id=order["id"],
                rider_id=rider["id"],
                status=OfferStatus.PENDING.value,
                round_number=100 + i,
                expires_at=utcnow() + timedelta(seconds=30),
            )
            db.add(off)
            db.commit()
            offer_ids.append(off.id)

    def do_accept(offer_id):
        return client.post(
            f"/api/riders/{rider['id']}/offers/{offer_id}/accept",
            headers={"Authorization": f"Bearer {rider['token']}"},
        )

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(do_accept, offer_ids))

    ok_count = sum(1 for r in results if r.status_code == 200)
    conflict_count = sum(1 for r in results if r.status_code == 409)
    assert ok_count == 1
    assert conflict_count == 2

    with get_db_session() as db:
        assert db.get(Rider, rider["id"]).active_load == 1


def test_expired_offer_rejected_and_redispatched_to_next_rider(client):
    """Late accept after 30s timeout is rejected and order moves to next nearest rider."""
    actors = create_actors(client, riders=2, restaurants=1, customers=1, capacity=2)
    rest = actors["restaurants"][0]
    cust_tok = actors["customers"][0]["token"]
    r1, r2 = actors["riders"][0], actors["riders"][1]

    order = place_and_pay_order(client, cust_tok, rest["id"], "timeout-1")
    client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "ACCEPTED"})
    client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "READY"})

    # Wait briefly for async dispatch worker to issue first offer
    deadline = time.time() + 3.0
    first_offer = None
    first_rider = None
    while time.time() < deadline and not first_offer:
        for r in (r1, r2):
            resp = client.get(f"/api/riders/{r['id']}/offers", headers={"Authorization": f"Bearer {r['token']}"})
            offers = resp.json()["offers"]
            if offers:
                first_offer = offers[0]
                first_rider = r
                break
        time.sleep(0.05)

    assert first_offer is not None, "Expected async worker to create a dispatch offer"

    # Force expiry to simulate 30s timeout
    with get_db_session() as db:
        off = db.get(DispatchOffer, first_offer["offer_id"])
        off.expires_at = utcnow() - timedelta(seconds=5)
        db.commit()

    late_accept = client.post(
        f"/api/riders/{first_rider['id']}/offers/{first_offer['offer_id']}/accept",
        headers={"Authorization": f"Bearer {first_rider['token']}"},
    )
    assert late_accept.status_code == 409
    assert late_accept.json()["error"]["code"] == "OFFER_EXPIRED"

    # Dispatch worker should move offer to the OTHER rider
    other_rider = r2 if first_rider["id"] == r1["id"] else r1
    get_dispatch_service().dispatch_order_once(order["id"])
    next_offers = client.get(
        f"/api/riders/{other_rider['id']}/offers",
        headers={"Authorization": f"Bearer {other_rider['token']}"},
    ).json()["offers"]
    assert len(next_offers) == 1
    assert next_offers[0]["order_id"] == order["id"]

    # Second rider accepts and completes delivery
    acc = client.post(
        f"/api/riders/{other_rider['id']}/offers/{next_offers[0]['offer_id']}/accept",
        headers={"Authorization": f"Bearer {other_rider['token']}"},
    )
    assert acc.status_code == 200
    assert client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {other_rider['token']}"}, json={"status": "PICKED_UP"}).status_code == 200
    assert client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {other_rider['token']}"}, json={"status": "DELIVERED"}).status_code == 200

    with get_db_session() as db:
        assert db.get(Order, order["id"]).status == OrderStatus.DELIVERED.value
        assert db.get(Rider, other_rider["id"]).active_load == 0
