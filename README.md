# Tomato Live — Order Dispatch & Live Tracking Backend

High-concurrency food delivery backend built with **FastAPI + SQLAlchemy + Asyncio**.
Implements all mandatory requirements (**M1–M7**), good-to-have items (**G1–G2**), and all three bonus features (**Order Batching, Surge-Aware Assignment, Rate Limiting**).

## Architecture Overview

```text
HTTP API (FastAPI + OpenAPI /docs)
 ├── Auth & Roles (JWT: customer, restaurant, rider, admin)
 ├── Orders API (Idempotency-Key + strict state machine + payment gate)
 ├── Rider Location Store (O(1) spatial grid index + 60s offline sweeper)
 ├── Async Dispatch Worker Pool (asyncio.Queue + 30s timeout reaper + CAS accept)
 ├── Realtime Gateway (SSE GET /api/orders/:id/track & WS /ws/orders/:id/track)
 ├── Payment Webhook (HMAC-SHA256 + 300s replay guard + idempotent event ledger)
 └── Grounded AI Support (tool calls to DB/telemetry + delay classifier for ops)
```

## Required Contract & Test Hooks

| Endpoint | Purpose |
|---|---|
| `POST /api/eval/actors` | Seeds riders, restaurants, customers near `{lat, lng}` and returns `{riders, restaurants, customers}` with JWT tokens (`ENABLE_EVAL_HOOKS=true`). |
| `POST /api/orders` | Creates order (`Idempotency-Key` header required). Returns order JSON containing `id`, `status`, `total`. |
| `POST /api/orders/:id/status` | Strict state transitions: `PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED` (with cancellation rules). `ACCEPTED` requires paid webhook. `READY` enqueues async dispatch. |
| `POST /api/payments/webhook` | Verifies `X-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`, rejects forged/replayed events, processes idempotently. |
| `POST /api/riders/:id/location` | High-frequency 5s GPS pings stored in spatial grid index; broadcasts live ETA updates to SSE/WS subscribers. |
| `GET /api/riders/:id/offers` | Returns `{"offers": [{"offer_id", "order_id", ...}]}` for active pending offers. |
| `POST /api/riders/:id/offers/:offerId/accept` | Atomic CAS offer acceptance (prevents double assignment, capacity overflow, and late accepts). |
| `GET /api/orders/:id` | Full order snapshot with live rider location, ETA, distance, and event timeline. |
| `GET /api/orders/:id/track` | Server-Sent Events (`text/event-stream`): `snapshot`, `status_update`, `rider_location`, `dispatch_offer`, `heartbeat`. |
| `WS /ws/orders/:id/track?token=<JWT>` | WebSocket equivalent of live tracking. |
| `POST /api/support/ask` | Grounded AI support answering status & delay questions strictly via real tool calls. |
| `GET /api/ops/delays` | Classified delay reasons across active orders for ops. |
| `GET /api/ops/surge` | Live local zone surge multiplier. |
| `GET /api/metrics` | Live counts of orders, online riders, location pings, dispatch stats, over-capacity invariant check. |
| `GET /docs` | Interactive Swagger OpenAPI documentation. |

## Quickstart (Local)

```bash
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload --port 8000
```

Open `http://127.0.0.1:8000/docs` for Swagger UI.

## Run Tests (including G1 Concurrency Races)

```bash
pytest -v
```

## Run Load Simulator (G2: 100 riders, 200 orders)

```bash
# Terminal 1
uvicorn app.main:app --port 8000

# Terminal 2
python scripts/simulator.py --base-url http://127.0.0.1:8000 --riders 100 --orders 200
```

## Environment Variables

See `.env.example`. Key variables for evaluation deployment:
- `ENABLE_EVAL_HOOKS=true`
- `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test`
- `JWT_SECRET=<strong-random-secret>`
- `GEMINI_API_KEY` or `OPENAI_API_KEY` *(optional — AI support falls back to deterministic, strictly DB-grounded tool execution if unset)*

## Deployment (Render / Railway / Docker)

- **Render**: Push to a public GitHub repo → New Blueprint → select `render.yaml`.
- **Docker**: `docker build -t tomato-live . && docker run -p 8000:8000 -e PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test -e ENABLE_EVAL_HOOKS=true tomato-live`
