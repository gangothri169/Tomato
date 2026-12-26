# Tomato Live — Complete Architecture & Technical Walkthrough Guide

> **Purpose:** This document captures every architectural, algorithmic, database, security, concurrency, and scaling detail of **Tomato Live** (`https://github.com/gangothri169/Tomato`, deployed at `https://tomato-a1ji.onrender.com`).

---

## 1. High-Level System Architecture

```mermaid
flowchart TD
    Clients["Clients (Customer / Restaurant / Rider / Admin / Eval Runner)"]
    API["FastAPI Application (app/main.py)"]
    RL["SlidingWindowRateLimiterMiddleware (per-actor token bucket)"]
    Auth["JWT Auth + Role Checks (app/auth.py)"]
    SM["Order State Machine (app/state_machine.py)"]
    DB[("SQLAlchemy DB (SQLite WAL / PostgreSQL)")]
    Loc["RiderLocationStore (0.01° Spatial Grid, O(1) writes, 60s TTL)"]
    Q["asyncio.Queue (Non-blocking Dispatch Queue)"]
    Workers["Async Dispatch Worker Pool (4 workers)"]
    Reaper["Background Reaper Loop (1s tick: 30s timeout + 60s offline sweep)"]
    Broker["RealtimeBroker (In-process Pub/Sub, bounded queues)"]
    SSE["SSE Stream (GET /api/orders/:id/track)"]
    WS["WebSocket Stream (WS /ws/orders/:id/track)"]
    Pay["Payment Webhook HMAC-SHA256 Verifier (app/payments.py)"]
    AI["Grounded AI Support (Tool Calls -> Gemini / OpenAI / Deterministic)"]

    Clients --> RL --> API
    API --> Auth
    API --> SM --> DB
    API --> Pay --> DB
    API --> Loc
    API --> AI --> DB
    AI --> Loc
    SM -- "on READY: enqueue_nowait()" --> Q
    Q --> Workers --> Loc
    Workers --> DB
    Workers --> Broker
    Reaper --> DB
    Reaper --> Loc
    Reaper -- "re-enqueue expired" --> Q
    Loc -- "live ETA update" --> Broker
    Broker --> SSE
    Broker --> WS
```

**Design principle:** `POST /api/orders/:id/status` **never** runs dispatch inside the HTTP request lifecycle. Transitioning to `READY` commits to the database and calls `enqueue_nowait(order_id)` via `loop.call_soon_threadsafe(...)`, returning immediately while background workers handle rider discovery and offer creation.

---

## 2. Repository File Map

| File | Responsibility |
|---|---|
| `app/main.py` | FastAPI app factory, `lifespan` startup/shutdown (DB init, bind event loop to `RealtimeBroker`, start `DispatchService`), CORS, rate limiter middleware, `X-Request-ID` middleware, uniform exception handlers (`AppError`, `RequestValidationError`, `HTTPException`, `Exception`). |
| `app/config.py` | Pydantic `BaseSettings` reading `.env` / environment variables with `@lru_cache` (`get_settings()`). |
| `app/errors.py` | `AppError(code, message, status_code, details)` and `error_response(...)` returning `{"error": {"code", "message", "details", "request_id"}}`. |
| `app/database.py` | SQLAlchemy 2.0 engine (`pool_size=30, max_overflow=60, pool_timeout=30`), SQLite pragmas (`WAL`, `synchronous=NORMAL`, `busy_timeout=30000`, `foreign_keys=ON`), `SessionLocal`, `get_db()`, `get_db_session()`. |
| `app/models.py` | ORM tables: `users`, `restaurants`, `riders`, `orders`, `dispatch_offers`, `payment_events`, `idempotency_keys`, `order_events`. |
| `app/schemas.py` | Pydantic v2 request/response validation schemas (`RegisterRequest`, `LoginRequest`, `CreateOrderRequest`, `UpdateOrderStatusRequest`, `RiderLocationRequest`, `EvalActorsRequest`, `SupportAskRequest`). |
| `app/auth.py` | `bcrypt` password hashing/verification, PyJWT HS256 token signing/decoding, `AuthContext`, `get_current_auth()` (supports `Authorization: Bearer` header and `?token=` query param for browser `EventSource`), `require_roles()`. |
| `app/state_machine.py` | `ALLOWED_TRANSITIONS`, `ROLE_TRANSITION_PERMISSIONS`, `validate_transition()` enforcing legal status jumps, role permissions, customer pre-pickup cancellation rule, and payment gate before `ACCEPTED`. |
| `app/eta.py` | `haversine_km()`, `bearing_degrees()`, `angular_difference()`, `estimate_eta_seconds()` (1.25× urban road factor, speed clamped to 10–45 km/h), `are_orders_batchable()`. |
| `app/location_store.py` | `RiderLocationStore`: thread-safe spatial grid index (`CELL_DEG = 0.01`, ~1.1 km cells) with `update_location()` O(1), `find_nearby()` O(k), `is_online()`, `sweep_stale()` (60s silence offline detection). |
| `app/realtime.py` | `RealtimeBroker`: async Pub/Sub broker with bounded `asyncio.Queue(maxsize=100)` per subscriber (drops oldest frame for slow consumers), thread-safe `publish_order_event_sync()`, `format_sse()`. |
| `app/dispatch.py` | `DispatchService`: `asyncio.Queue` worker pool (4 workers), startup recovery of unassigned `READY` orders, progressive radius expansion (5→10→15 km), `compute_zone_surge_multiplier()`, `_score_candidate()`, `_check_batch_compatibility()`, `accept_offer_atomic()` (CAS), `decline_offer()`, `expire_stale_offers_and_sweep_riders()`. |
| `app/payments.py` | `compute_webhook_signature()` and `verify_webhook_signature()` (`X-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`, 300s replay window, constant-time `hmac.compare_digest`). |
| `app/ai_support.py` | Grounded tool functions (`tool_get_order_status`, `tool_get_order_timeline`, `tool_get_rider_location_and_eta`, `tool_classify_delay_reason`) + LLM callers (`_try_gemini_answer`, `_try_openai_answer`) + deterministic tool-grounded fallback. |
| `app/rate_limit.py` | `SlidingWindowRateLimiterMiddleware`: per-actor Bearer token sliding-window limiter with `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `Retry-After`, and `429` responses. |
| `app/routes/auth_routes.py` | `POST /api/auth/register`, `POST /api/auth/login`, `GET /api/auth/me`. |
| `app/routes/orders_routes.py` | `POST /api/orders`, `GET /api/orders/:id`, `POST /api/orders/:id/status`, `GET /api/orders/:id/track` (SSE), `WS /ws/orders/:id/track`. |
| `app/routes/riders_routes.py` | `POST /api/riders/:id/location`, `GET /api/riders/:id/offers`, `POST /api/riders/:id/offers/:offerId/accept`, `POST /api/riders/:id/offers/:offerId/decline`. |
| `app/routes/payments_routes.py` | `POST /api/payments/webhook`. |
| `app/routes/support_routes.py` | `POST /api/support/ask`. |
| `app/routes/eval_routes.py` | `POST /api/eval/actors` (gated by `ENABLE_EVAL_HOOKS`). |
| `app/routes/ops_routes.py` | `GET /api/health`, `GET /api/metrics`, `GET /api/ops/delays`, `GET /api/ops/surge`. |
| `scripts/simulator.py` | Async load simulator (`--riders 100 --orders 200`) verifying 0 double assignments & 0 over-capacity riders. |
| `tests/*.py` | 12 pytest tests covering auth, idempotency, state machine, payment webhook security, dispatch concurrency races, capacity overflow, expired offer re-dispatch, location store 60s expiry, AI support grounding, and bonus endpoints. |
| `Dockerfile` & `render.yaml` | Container & Render Blueprint deployment configuration. |

---

## 3. Database Schema (`app/models.py`)

- **`users`**: `id` (`usr_*`), `email` (unique), `name`, `role` (`customer|restaurant|rider|admin`), `password_hash`, `created_at`.
- **`restaurants`**: `id` (`rest_*`), `owner_user_id` (FK), `name`, `lat`, `lng`, `prep_time_minutes`.
- **`riders`**: `id` (`rid_*`), `user_id` (FK unique), `name`, `capacity` (default 2), `active_load` (default 0), `is_online`, `lat`, `lng`, `heading`, `speed_mps`, `last_seen_at`.
- **`orders`**: `id` (`ord_*`), `customer_id`, `restaurant_id`, `assigned_rider_id` (nullable FK), `batch_id`, `status` (default `PLACED`), `payment_status` (default `PENDING`), `total`, `currency`, `items` (JSON), `pickup_lat/lng`, `dropoff_lat/lng`, `surge_multiplier`, `estimated_prep_minutes`, `eta_seconds`, `distance_km`, `delay_reason`, `cancel_reason`, `dispatch_attempts`, `version`, lifecycle timestamps (`created_at`, `accepted_at`, `ready_at`, `assigned_at`, `picked_up_at`, `delivered_at`, `cancelled_at`).
  - Indexes: `(status, assigned_rider_id)`, `(status, ready_at)`.
- **`dispatch_offers`**: `id` (`off_*`), `order_id`, `rider_id`, `status` (`PENDING|ACCEPTED|DECLINED|EXPIRED|CANCELLED`), `round_number`, `distance_km`, `score`, `is_batched`, `surge_multiplier`, `created_at`, `expires_at`, `responded_at`.
  - Unique constraint: `(order_id, rider_id, round_number)`.
  - Indexes: `(rider_id, status, expires_at)`, `(order_id, status)`.
- **`payment_events`**: `id` (provider event ID, primary key for idempotency), `order_id`, `event_type`, `amount`, `signature_header`, `payload` (JSON), `processed_at`.
- **`idempotency_keys`**: `key`, `user_id`, `endpoint` (unique triple), `request_hash` (SHA-256), `status_code`, `response_body` (JSON).
- **`order_events`**: immutable audit timeline (`event_type`, `from_status`, `to_status`, `actor_id`, `actor_role`, `details`, `created_at`).

---

## 4. Deep-Dive on Critical Flows

### 4.1 Concurrency-Safe Dispatch & Preventing Double Assignment (`app/dispatch.py`)
In `accept_offer_atomic(rider_id, offer_id)`:
1. Acquired inside `_accept_lock` (and enforced at the DB level by conditional SQL `UPDATE`s so PostgreSQL multi-pod deployments enforce the exact same invariants without relying on in-process locks).
2. Validates offer exists, belongs to `rider_id`, `status == 'PENDING'`, and `expires_at > now`.
3. **CAS #1 on `orders`:**
   ```sql
   UPDATE orders
   SET assigned_rider_id = :rid, assigned_at = :now, updated_at = :now,
       delay_reason = NULL, version = version + 1
   WHERE id = :oid AND status = 'READY' AND assigned_rider_id IS NULL
   ```
   If `rowcount != 1`, the offer is marked `CANCELLED` and API returns `409 ORDER_ALREADY_ASSIGNED`.
4. **CAS #2 on `riders`:**
   ```sql
   UPDATE riders
   SET active_load = active_load + 1
   WHERE id = :rid AND active_load < capacity
   ```
   If `rowcount != 1`, the **entire transaction rolls back** (undoing CAS #1!) and API returns `409 RIDER_AT_CAPACITY`.
5. Marks winning offer `ACCEPTED`, cancels all competing `PENDING` offers for the same order, recalculates ETA, writes `rider_assigned` event, commits, and broadcasts SSE/WS event.
6. On `DELIVERED` or `CANCELLED`, `active_load` is safely decremented (`WHERE active_load > 0`).

### 4.2 Timeout Handling (30 Seconds)
- Every offer is created with `expires_at = now + 30s`.
- `_reaper_loop` ticks every `1.0s`:
  - Sweeps riders silent `>= 60s` offline in both `RiderLocationStore` and `riders.is_online = false`.
  - Finds `PENDING` offers with `expires_at <= now`, marks them `EXPIRED`, logs `offer_expired`, and re-enqueues the `order_id`.
  - Next dispatch attempt excludes all `rider_id`s already present in `dispatch_offers` for that order (`tried_rider_ids`), so the offer moves to the **next nearest available rider**.
- If a rider calls `/accept` *after* 30s (even before the reaper tick), `accept_offer_atomic` checks `offer.expires_at <= now`, marks it `EXPIRED`, re-enqueues the order, and returns `409 OFFER_EXPIRED`.

### 4.3 Scaling Rider Location Writes (`app/location_store.py`)
- 50,000 orders/day with thousands of riders pinging every 5 seconds would overload a relational DB if every ping ran `UPDATE riders`.
- **Solution:**
  1. Every `POST /api/riders/:id/location` writes to `RiderLocationStore` in **O(1)** (`dict` + `0.01°` grid cell `set` update).
  2. Nearest-rider queries scan **only** neighboring grid cells covering `radius_km` (**O(k)**) and sort by exact Haversine distance.
  3. Idle rider rows flush to SQLite only on online transition or every **15 seconds** (or immediately when the rider has active assigned orders needing ETA updates).
  4. Riders silent `>= 60s` are excluded immediately on read and purged by the reaper.
  5. **Horizontal scale path:** swap `RiderLocationStore` for **Redis GEO (`GEOADD` / `GEOSEARCH`)** + key TTLs when scaling to multiple API pods.

### 4.4 Order State Machine & Payment Gate (`app/state_machine.py`)
```text
PLACED --(restaurant/admin, ONLY if payment_status == PAID)--> ACCEPTED
ACCEPTED --(restaurant/admin, enqueues async dispatch)--> READY
READY --(assigned rider/admin)--> PICKED_UP
PICKED_UP --(assigned rider/admin, frees rider load)--> DELIVERED

Cancellation:
  PLACED / ACCEPTED / READY -> CANCELLED (customer, restaurant, admin)
  PICKED_UP -> CANCELLED (restaurant, admin only — customer blocked)
  DELIVERED / CANCELLED -> terminal (all further transitions return 409)
```

### 4.5 Payment Webhook Security (`app/payments.py`, `app/routes/payments_routes.py`)
- Reads **raw request bytes** (`await request.body()`) before JSON parsing.
- Parses header `X-Signature: t=<unix>,v1=<hex>`.
- Checks replay tolerance: `abs(now - int(t)) <= 300s` (stale timestamps return `401 SIGNATURE_EXPIRED`).
- Computes `HMAC-SHA256(PAYMENT_WEBHOOK_SECRET, f"{t}.".encode() + raw_body)` and compares via constant-time `hmac.compare_digest` (prevents timing attacks; forged signatures return `401 INVALID_SIGNATURE`).
- Idempotency: `payment_events.id` is the primary key; duplicate provider event IDs return `200 OK` with `"idempotent_replay": true` without mutating state twice.

### 4.6 Realtime Tracking & Dynamic ETA (`app/realtime.py`, `app/eta.py`)
- `GET /api/orders/:id/track` (`text/event-stream`) and `WS /ws/orders/:id/track?token=<JWT>` emit:
  - `snapshot` on connect
  - `dispatch_offer`, `rider_assigned`, `status_update`, `rider_location`, `payment_update`
  - `heartbeat` every 15s
- Each subscriber has a bounded `asyncio.Queue(maxsize=100)` so slow clients drop old frames rather than blocking writers.
- ETA uses Haversine × `1.25` urban road factor and rider live speed clamped to `10–45 km/h` (+ `90s` pickup handover buffer before `PICKED_UP`).

### 4.7 Grounded AI Support & Delay Classification (`app/ai_support.py`)
- `POST /api/support/ask` always executes 4 real read tools first:
  1. `tool_get_order_status`
  2. `tool_get_order_timeline`
  3. `tool_get_rider_location_and_eta`
  4. `tool_classify_delay_reason` → classifies `PAYMENT_PENDING`, `RESTAURANT_CONFIRMATION_DELAY`, `KITCHEN_PREP_DELAY`, `RIDER_OFFER_TIMEOUTS`, `RIDER_SHORTAGE`, `PICKUP_DELAY`, `BATCHED_ROUTE_TRANSIT`, `TRAFFIC_OR_TRANSIT_DELAY`, `ON_TIME_DELIVERED`, etc.
- Calls **Gemini** (`GEMINI_API_KEY`) or **OpenAI** (`OPENAI_API_KEY`) strictly with verified tool JSON and instruction never to invent statuses; falls back to a deterministic grounded answer if no key is configured or provider errors occur.
- Persists classified `delay_reason` on the order for `GET /api/ops/delays`.

### 4.8 Bonus Features Implemented
1. **Order Batching (`app/eta.py`, `app/dispatch.py`)**: Riders with `capacity >= 2` can be offered a second `READY` order when pickups are within `1.5 km` and dropoffs are within `2.5 km` (or bearing difference `<= 65°`). Scored with a `-0.6` batch bonus and grouped under a shared `batch_id`.
2. **Surge-Aware Assignment (`app/dispatch.py`, `GET /api/ops/surge`)**: Computes zone surge (`1.0×` → `1.25×` → `1.5×` → `2.0×`) from local unassigned `READY` orders vs nearby online riders; balances rider load penalty during peaks.
3. **Rate Limiting (`app/rate_limit.py`)**: Sliding-window per-actor Bearer token limiter returning `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `Retry-After`, and `429 RATE_LIMIT_EXCEEDED`. Keying by actor token avoids false throttling when 100+ simulated riders share one evaluator IP.

---

## 5. Thread-Safety Fix Caught During Testing
- Sync FastAPI route handlers execute in a worker threadpool, **not** on the main `asyncio` event loop.
- Calling `asyncio.Queue.put_nowait()` from a worker thread does not wake the event loop selector.
- **Fix:** Bind `self._loop = asyncio.get_running_loop()` during lifespan startup and use `loop.call_soon_threadsafe(...)` in both `DispatchService.enqueue_nowait()` and `RealtimeBroker.publish_order_event_sync()`.

---

## 6. Verified Results
- **Unit & concurrency race tests (`python -m pytest -v`):** `12 passed in 4.66s`
- **Load simulator (`scripts/simulator.py --riders 100 --orders 200`):**
  - Elapsed: `72.71s`
  - Orders placed: `200`, assigned: `203` (including 3 recovered `READY` orders from prior run)
  - Double assignments: **`0`**
  - Over-capacity riders: **`0`**
  - Batched assignments: **`24`**
  - Location pings ingested: **`2,792`**
- **Live Render deployment (`https://tomato-a1ji.onrender.com`):**
  - `GET /api/health` → `200 OK`
  - `GET /docs` → `200 OK`
  - `POST /api/eval/actors` → `200 OK`

---

## 7. Quick Q&A Cheat Sheet for Walkthrough
- **Q: How do you prevent double assignment?**  
  A: Two atomic conditional SQL `UPDATE`s (CAS on `orders.assigned_rider_id IS NULL` and `riders.active_load < capacity`) in one transaction; if the second fails, the first rolls back. All competing offers are immediately cancelled.
- **Q: What happens when a rider accepts after the 30s timeout?**  
  A: Both the background 1s reaper and the `/accept` handler check `expires_at <= now`, mark the offer `EXPIRED`, re-enqueue the order excluding previously tried riders, and return `409 OFFER_EXPIRED`.
- **Q: How do location writes scale for 50k orders/day?**  
  A: Writes hit the in-memory `0.01°` spatial grid in O(1), nearest-rider queries scan only adjacent cells in O(k), and idle DB flushes are throttled to every 15s. Horizontally, the same interface maps 1:1 to Redis GEO (`GEOADD`/`GEOSEARCH`).
- **Q: Why does AI support never hallucinate statuses?**  
  A: It always executes real DB/location read tools first and only passes verified JSON outputs to the LLM with a strict grounding prompt — plus a deterministic tool-grounded fallback if no LLM key is present.
- **Q: How would you move from single-node SQLite to multi-node production?**  
  A: Switch `DATABASE_URL` to PostgreSQL (row-level locks + conditional `UPDATE`s), replace in-memory `RiderLocationStore` with Redis GEO, replace `asyncio.Queue` with Redis Streams/RabbitMQ/SQS, and back `RealtimeBroker` with Redis Pub/Sub.
