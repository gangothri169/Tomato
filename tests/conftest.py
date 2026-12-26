from __future__ import annotations

import os
import tempfile
import time

# Configure isolated test environment BEFORE importing app modules
_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()

os.environ["DATABASE_URL"] = f"sqlite:///{_tmp_db.name}"
os.environ["PAYMENT_WEBHOOK_SECRET"] = "whsec_aiopen_r2_test"
os.environ["ENABLE_EVAL_HOOKS"] = "true"
os.environ["ENABLE_RATE_LIMITING"] = "false"
os.environ["DISPATCH_REAPER_INTERVAL_SECONDS"] = "0.2"

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.database import Base, engine, init_db
from app.location_store import get_location_store
from app.main import app
from app.payments import compute_webhook_signature

get_settings.cache_clear()


@pytest.fixture(autouse=True)
def reset_state():
    Base.metadata.drop_all(bind=engine)
    init_db()
    get_location_store().clear()
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def sign_webhook(raw_body: bytes, timestamp: int | None = None, secret: str = "whsec_aiopen_r2_test") -> str:
    ts = timestamp if timestamp is not None else int(time.time())
    sig = compute_webhook_signature(secret, ts, raw_body)
    return f"t={ts},v1={sig}"


def create_actors(client: TestClient, riders: int = 2, restaurants: int = 1, customers: int = 1, capacity: int = 2):
    resp = client.post(
        "/api/eval/actors",
        json={
            "riders": riders,
            "restaurants": restaurants,
            "customers": customers,
            "near": {"lat": 12.9716, "lng": 77.5946},
            "rider_capacity": capacity,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def place_and_pay_order(client: TestClient, customer_token: str, restaurant_id: str, idem_key: str, total: float = 350.0):
    resp = client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {customer_token}", "Idempotency-Key": idem_key},
        json={
            "restaurant_id": restaurant_id,
            "items": [{"name": "Paneer Biryani", "quantity": 1, "price": total}],
            "total": total,
            "dropoff": {"lat": 12.9850, "lng": 77.6100},
        },
    )
    assert resp.status_code == 201, resp.text
    order = resp.json()

    import json
    body = json.dumps({
        "id": f"evt_pay_{idem_key}",
        "type": "payment.succeeded",
        "data": {"order_id": order["id"], "amount": total},
    }).encode("utf-8")
    pay_resp = client.post(
        "/api/payments/webhook",
        content=body,
        headers={"Content-Type": "application/json", "X-Signature": sign_webhook(body)},
    )
    assert pay_resp.status_code == 200, pay_resp.text
    return order
