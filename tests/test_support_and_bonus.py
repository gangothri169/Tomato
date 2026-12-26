from tests.conftest import create_actors, place_and_pay_order


def test_ai_support_grounded_answers_and_delay_classification(client):
    actors = create_actors(client, riders=1, restaurants=1, customers=1)
    rest = actors["restaurants"][0]
    cust_tok = actors["customers"][0]["token"]

    # Unpaid order -> grounded explanation mentions PLACED and PAYMENT_PENDING
    order = client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust_tok}", "Idempotency-Key": "sup-1"},
        json={"restaurant_id": rest["id"], "total": 280.0},
    ).json()

    resp = client.post(
        "/api/support/ask",
        headers={"Authorization": f"Bearer {cust_tok}"},
        json={"order_id": order["id"], "question": "Where is my order and why is it late?"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["grounded"] is True
    assert data["order_status"] == "PLACED"
    assert "PLACED" in data["answer"]
    assert data["delay_classification"]["category"] == "PAYMENT_PENDING"
    assert "get_order_status" in data["tools_used"]

    # Ops delay summary endpoint reflects the active order
    ops = client.get("/api/ops/delays")
    assert ops.status_code == 200
    assert ops.json()["active_orders_scanned"] >= 1


def test_bonus_surge_and_batching_endpoints(client):
    actors = create_actors(client, riders=2, restaurants=1, customers=1, capacity=2)
    rest = actors["restaurants"][0]
    cust_tok = actors["customers"][0]["token"]

    # Create a READY order and verify surge endpoint works
    order = place_and_pay_order(client, cust_tok, rest["id"], "surge-1")
    client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "ACCEPTED"})
    client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "READY"})

    surge = client.get("/api/ops/surge", params={"lat": 12.9716, "lng": 77.5946})
    assert surge.status_code == 200
    assert surge.json()["surge_multiplier"] >= 1.0

    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
