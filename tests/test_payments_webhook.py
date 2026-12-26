import json
import time

from tests.conftest import create_actors, sign_webhook


def test_payment_webhook_valid_forged_replayed(client):
    actors = create_actors(client, riders=1, restaurants=1, customers=1)
    cust_tok = actors["customers"][0]["token"]
    rest_id = actors["restaurants"][0]["id"]

    order = client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust_tok}", "Idempotency-Key": "k-wh-1"},
        json={"restaurant_id": rest_id, "total": 500.0},
    ).json()

    body = json.dumps({
        "id": "evt_unique_1",
        "type": "payment.succeeded",
        "data": {"order_id": order["id"], "amount": 500.0},
    }).encode("utf-8")

    # 1. Missing signature rejected
    r_missing = client.post("/api/payments/webhook", content=body, headers={"Content-Type": "application/json"})
    assert r_missing.status_code == 401

    # 2. Forged signature rejected
    r_forged = client.post(
        "/api/payments/webhook",
        content=body,
        headers={"Content-Type": "application/json", "X-Signature": f"t={int(time.time())},v1=deadbeef"},
    )
    assert r_forged.status_code == 401

    # 3. Stale timestamp (replay attack > 300s old) rejected
    old_ts = int(time.time()) - 600
    r_stale = client.post(
        "/api/payments/webhook",
        content=body,
        headers={"Content-Type": "application/json", "X-Signature": sign_webhook(body, timestamp=old_ts)},
    )
    assert r_stale.status_code == 401

    # 4. Valid signature succeeds
    valid_sig = sign_webhook(body)
    r_ok = client.post(
        "/api/payments/webhook",
        content=body,
        headers={"Content-Type": "application/json", "X-Signature": valid_sig},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["idempotent_replay"] is False
    assert r_ok.json()["payment_status"] == "PAID"

    # 5. Replayed event ID is processed idempotently
    r_replay = client.post(
        "/api/payments/webhook",
        content=body,
        headers={"Content-Type": "application/json", "X-Signature": valid_sig},
    )
    assert r_replay.status_code == 200
    assert r_replay.json()["idempotent_replay"] is True
