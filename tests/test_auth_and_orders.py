from tests.conftest import create_actors, place_and_pay_order


def test_eval_actors_contract(client):
    data = create_actors(client, riders=3, restaurants=2, customers=2, capacity=2)
    assert len(data["riders"]) == 3
    assert len(data["restaurants"]) == 2
    assert len(data["customers"]) == 2
    assert set(data["riders"][0].keys()) == {"id", "token", "capacity"}
    assert set(data["restaurants"][0].keys()) == {"id", "token"}
    assert set(data["customers"][0].keys()) == {"id", "token"}


def test_auth_register_login_and_error_format(client):
    reg = client.post(
        "/api/auth/register",
        json={"email": "alice@test.com", "password": "secretpassword", "name": "Alice", "role": "customer"},
    )
    assert reg.status_code == 201
    token = reg.json()["token"]

    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["role"] == "customer"

    bad_login = client.post("/api/auth/login", json={"email": "alice@test.com", "password": "wrong"})
    assert bad_login.status_code == 401
    err = bad_login.json()
    assert "error" in err and "code" in err["error"] and "message" in err["error"]


def test_idempotent_order_creation(client):
    actors = create_actors(client, riders=1, restaurants=1, customers=1)
    cust_tok = actors["customers"][0]["token"]
    rest_id = actors["restaurants"][0]["id"]

    payload = {"restaurant_id": rest_id, "total": 420.0, "items": [{"name": "Dosa", "quantity": 2, "price": 210.0}]}
    r1 = client.post("/api/orders", headers={"Authorization": f"Bearer {cust_tok}", "Idempotency-Key": "k-123"}, json=payload)
    r2 = client.post("/api/orders", headers={"Authorization": f"Bearer {cust_tok}", "Idempotency-Key": "k-123"}, json=payload)
    assert r1.status_code == 201
    assert r2.status_code == 201
    assert r1.json()["id"] == r2.json()["id"]
    assert r1.json()["status"] == "PLACED"
    assert r1.json()["total"] == 420.0
    assert r2.headers.get("X-Idempotent-Replay") == "true"


def test_order_state_machine_and_payment_gate(client):
    actors = create_actors(client, riders=1, restaurants=1, customers=1)
    cust_tok = actors["customers"][0]["token"]
    rest = actors["restaurants"][0]

    # Create unpaid order
    r = client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust_tok}", "Idempotency-Key": "k-unpaid"},
        json={"restaurant_id": rest["id"], "total": 199.0},
    )
    order_id = r.json()["id"]

    # Restaurant CANNOT accept before payment succeeds
    acc_fail = client.post(
        f"/api/orders/{order_id}/status",
        headers={"Authorization": f"Bearer {rest['token']}"},
        json={"status": "ACCEPTED"},
    )
    assert acc_fail.status_code == 409
    assert acc_fail.json()["error"]["code"] == "PAYMENT_REQUIRED"

    # Illegal jump PLACED -> READY rejected
    jump = client.post(
        f"/api/orders/{order_id}/status",
        headers={"Authorization": f"Bearer {rest['token']}"},
        json={"status": "READY"},
    )
    assert jump.status_code == 409
    assert jump.json()["error"]["code"] == "INVALID_STATE_TRANSITION"

    # Paid order can follow PLACED -> ACCEPTED -> READY
    paid_order = place_and_pay_order(client, cust_tok, rest["id"], "k-paid-1", total=300.0)
    oid = paid_order["id"]
    assert client.post(f"/api/orders/{oid}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "ACCEPTED"}).status_code == 200
    assert client.post(f"/api/orders/{oid}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "READY"}).status_code == 200
