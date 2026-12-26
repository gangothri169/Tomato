import time

from app.location_store import RiderLocationStore
from tests.conftest import create_actors, place_and_pay_order


def test_location_store_radius_and_60s_offline_detection():
    store = RiderLocationStore(offline_seconds=60)
    now = time.time()
    store.update_location("r_near", 12.9720, 77.5950, timestamp=now)
    store.update_location("r_mid", 12.9900, 77.6100, timestamp=now)
    store.update_location("r_stale", 12.9717, 77.5947, timestamp=now - 65)  # Silent > 60s

    nearby = store.find_nearby(12.9716, 77.5946, radius_km=5.0, now=now)
    ids = [r[0] for r in nearby]
    assert ids == ["r_near", "r_mid"]
    assert "r_stale" not in ids
    assert store.is_online("r_stale", now=now) is False

    swept = store.sweep_stale(now=now)
    assert swept == ["r_stale"]


def test_rider_location_endpoint_and_eta_update(client):
    actors = create_actors(client, riders=1, restaurants=1, customers=1)
    rider = actors["riders"][0]
    rest = actors["restaurants"][0]
    cust_tok = actors["customers"][0]["token"]

    ping = client.post(
        f"/api/riders/{rider['id']}/location",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"lat": 12.9716, "lng": 77.5946, "heading": 90, "speed_mps": 7.0},
    )
    assert ping.status_code == 200
    assert ping.json()["online"] is True

    order = place_and_pay_order(client, cust_tok, rest["id"], "loc-1")
    details = client.get(f"/api/orders/{order['id']}", headers={"Authorization": f"Bearer {cust_tok}"})
    assert details.status_code == 200
    body = details.json()
    assert body["eta_seconds"] > 0
    assert body["distance_km"] > 0
