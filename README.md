# Warehouse Operations Service

Full-stack warehouse order management system built with FastAPI, React, PostgreSQL, and Docker.

This project simulates a real-world warehouse workflow:
Order → Reserve → Start Pick → Confirm Pick → Ship

## 🌐 Live Demo

- **Frontend:** https://fastapi-auth-orders-v3.vercel.app
- **API Docs (Swagger):** https://warehouse-api-pzhs.onrender.com/docs

---

## ✅ Key Capabilities

- End-to-end order workflow
- Role-Based Access Control (RBAC)
- Transaction-safe stock handling
- Integration tests for every endpoint and workflow
- CI/CD with GitHub Actions

---

## 🧱 Tech Stack

**Backend**
- FastAPI, SQLAlchemy, PostgreSQL (hosted on Supabase), Alembic
- Docker / Docker Compose
- Pytest (73 tests, run in CI)
- GitHub Actions (CI)

**Frontend**
- React + TypeScript + Vite
- Role-aware navigation based on backend RBAC
- JWT access + refresh token flow
- Operational dashboard with live order metrics
- Orders workspace with product catalog and lifecycle controls
- Inventory management with stock history and CSV export
- Admin panel for user and role management

---

## 🚀 Features

### Core Functionality

- Order lifecycle management (create → reserve → start pick → confirm pick → ship)
- Stock reservation with transactional safety (FOR UPDATE locking)
- Idempotent operations (retry-safe endpoints)
- Audit trail for all state transitions
- Background archive worker: completed orders archived after 5 minutes (async)
- Product and inventory management with stock history

### Authentication & Security

- JWT authentication (access + refresh tokens)
- User registration with email/password and profile fields
- Password recovery via 6-digit email reset code with expiration and attempt limits
- Refresh token invalidation after password reset
- Forgot-password sends exactly one reset email; no secrets or reset codes in logs
- No debug email endpoint (`/auth/test-email` was removed)
- Rate limiting per endpoint: `429` with a `Retry-After` header (limits in Notes)
- Role-Based Access Control (RBAC): `admin`, `operator`, `service`
- Request ID middleware for traceability
- Global exception handling

### Data Integrity (Enterprise-grade)

- Soft delete for users (`is_deleted`, `deleted_at`)
- Protection against deleting the last active admin (API level + DB trigger)
- Role validation and access enforcement
- Admin audit trail for user role changes and soft deletions

### Observability

- Structured logging with request correlation (`X-Request-ID`)
- Metrics endpoint (admin-only, Prometheus)
- Health endpoints (`/ops/live`, `/ops/ready`)
- External uptime monitoring via UptimeRobot (pings `/ops/live`)

### Frontend (React)

**Operational Dashboard**
- Live order metrics by status: Total / New / Reserved / In Progress / Shipped / Cancelled / Failed reservation, archived orders included; Total is the sum of the cards; admins see the whole warehouse, operators the orders visible to them
- Recent activity feed with search, status filter, and role filter
- Full audit trail search by Order ID (all events, not just recent)
- Workflow overview visualization (NEW → RESERVED → PICKING → PICKED → SHIPPED)
- Quick actions panel, with a link to system metrics for admins

**Orders Workspace**
- Product catalog with search by name, SKU, or ID
- Quantity selector per product and one-click order creation
- "Load and operate" panel: fetch any order by ID and execute lifecycle transitions
- My orders view with status badges (color-coded), item preview, and last activity timestamp
- Order stats summary (Active / New / In progress)
- Toggle between active and archived orders
- Date range filter + search + CSV export

**Inventory Management**
- Product cards with stock levels and LOW STOCK / HEALTHY indicators
- Modify stock directly from the UI
- Inventory history table: user, SKU, delta (+/-), before/after stock, timestamp
- Date range filtering, search, and CSV export

**Admin Panel**
- User list with role badges
- Role management and profile editing per user
- Soft delete with last-admin protection enforced in UI

**Profile Page**
- Live session data from `/auth/me` (display name, email, user ID, role)
- Edit profile inline
- Session security panel (tokens intentionally not exposed in UI)

---

## 🎯 Design Decisions

- Service layer separates business logic from routes
- FOR UPDATE locking prevents race conditions on stock reservation
- Every order action locks the order row before checking its status, so simultaneous requests on one order take turns; products are locked in id order
- A refresh token is used in one atomic update, so the same token sent twice at once works only once
- DB trigger protects the last active admin as a final safeguard
- Dedicated audit table for admin actions (role changes, soft deletes)
- Archive worker runs as async background task on app lifespan

---

## 🔐 Roles & Permissions

| Role     | Permissions                                          |
|----------|------------------------------------------------------|
| admin    | Full access + user management                        |
| operator | Order workflow                                       |
| service  | Integration endpoints + product/inventory management |

---

## 📊 Architecture Overview

```
Request
↓
FastAPI Router
↓
Pydantic Validation
↓
Dependencies (Auth, RBAC, DB)
↓
Business Logic (Services)
↓
Database (PostgreSQL)
↓
Response (JSON)
```

---

## 📨 Event Publishing

Order lifecycle changes are published to Kafka (Aiven, SASL_SSL) via a transactional outbox: each event is written to an `outbox_events` table in the same DB transaction as the business change it describes (create, reserve, release, pick), and a background worker polls unpublished rows and publishes them to Kafka, so an event only ever exists if its transaction actually committed, and nothing is lost if the worker crashes mid-pass.

Every published message shares the same envelope:

```json
{
  "event_id": "c5b0bf9f-9d2d-442d-b39c-a80141ed6917",
  "event_type": "wms.order.audit",
  "occurred_at": "2026-09-11T12:20:10.655044+00:00",
  "order_id": 32,
  "request_id": "d6r2-reserve-1789129210",
  "payload": { }
}
```

- Managed Kafka on Aiven (free tier), `SASL_SSL` with a dedicated service account whose ACLs allow only the `wms.*` topics
- The CA certificate is provided to Render as a Secret File; its path goes in `KAFKA_SSL_CA_PATH`
- The worker claims one row at a time with `FOR UPDATE SKIP LOCKED`, so two replicas never publish the same row
- A row is never marked published when Kafka is down: it stays in the outbox and is retried on the next poll
- The API starts and serves requests even when Kafka is down: the producer reconnects in the background with backoff (5 s, doubling up to 5 min), logging a warning on each failed attempt
- While the producer is not connected, the outbox worker skips its pass without touching the rows, so events wait in the outbox and nothing is lost
- At-least-once delivery: a row can be sent again if the worker stops between the broker ack and the commit. `event_id` is the outbox row id, so consumers can dedupe on it
- Local development without Kafka: if `KAFKA_BOOTSTRAP_SERVERS` is empty, the producer stays off and events wait in the outbox until Kafka is available

### Topics

The topic name equals `event_type`. There are four topics:

**`wms.order.audit`**: mirrors every `OrderEvent` audit row (`{action, from_status, to_status, actor_role}`), written on order creation and on every status transition (reserve, start-pick, confirm-pick, ship, cancel, failed reservation).

```json
{
  "payload": {
    "action": "STATUS_CHANGE",
    "from_status": "NEW",
    "to_status": "RESERVED",
    "actor_role": "operator"
  }
}
```

Statuses are plain names. Events and `order_events` rows written before T-003 carry the old form (`"OrderStatus.NEW"`) and are kept as they are; Warehouse Intelligence and the admin dashboard read both forms.

**`wms.stock.reserved`**: emitted when stock is successfully reserved for an order.

```json
{
  "payload": {
    "order_id": 32,
    "products": [
      { "product_id": 1, "sku": "SKU-010", "name": "Laptop ASUS ROG 105", "stock_qty": 78 }
    ]
  }
}
```

**`wms.stock.released`**: emitted when previously reserved stock is returned to inventory (e.g. order cancelled after reservation).

```json
{
  "payload": {
    "order_id": 33,
    "products": [
      { "product_id": 1, "sku": "SKU-010", "name": "Laptop ASUS ROG 105", "stock_qty": 78 }
    ]
  }
}
```

**`wms.pick.completed`**: emitted when an order's items are confirmed picked.

```json
{
  "payload": {
    "order_id": 32,
    "items": [
      { "product_id": 1, "qty": 1 }
    ]
  }
}
```

---

## 🧪 Running Locally

### Configure environment

```bash
cp Backend/.env.example Backend/.env
```

`Backend/.env.example` contains placeholders only. Put real values in `Backend/.env`, which is gitignored.

### Start services

```bash
docker compose up --build
```

### Stop services

```bash
docker compose down
```

### Run migrations

```bash
docker compose exec api alembic upgrade head
```

### Run tests

```bash
docker compose exec api pytest -q
```

---

## ⚙️ CI

GitHub Actions runs automatically on push and pull request:
- Build Docker services
- Run Alembic migrations
- Run the test suite
- Show container logs on failure

---

## 📋 API Endpoints

### Ops
- `GET /ops/live`: Liveness probe
- `GET /ops/ready`: Readiness probe (DB)
- `GET /ops/activity`: Recent activity feed
- `POST /ops/archive-orders`: Archive completed orders

### Auth
- `POST /auth/register`
- `POST /auth/login`
- `POST /auth/forgot-password`
- `POST /auth/reset-password`
- `POST /auth/refresh`
- `POST /auth/logout`
- `GET /auth/me`
- `PATCH /auth/me`

### Orders
- `POST /orders`
- `GET /orders/products`: List products
- `GET /orders/{order_id}`
- `GET /orders/my`
- `GET /orders/status-counts`: number of orders per status, archived included; admins get all orders, operators the same orders as `/orders/my`, every status present
- `GET /orders/{order_id}/events`
- `POST /orders/{order_id}/reserve`
- `POST /orders/{order_id}/retry-reserve`
- `POST /orders/{order_id}/start-pick`
- `POST /orders/{order_id}/confirm-pick`
- `POST /orders/{order_id}/ship`
- `POST /orders/{order_id}/cancel`

### Integrations (service only)
- `POST /integrations/orders`: Create order. `source_company` and `reference` are required and act as an idempotency key:
  - `201 Created`: new order
  - `200 OK`: retry with the same `(source_company, reference)` and the same items; returns the existing order, nothing new is written
  - `409 Conflict`: same `(source_company, reference)` with different items
  - `422`: `reference` missing
- `POST /integrations/orders/{order_id}/reserve`: a `409` (insufficient stock) moves the order to `FAILED_RESERVATION`
- `POST /integrations/orders/{order_id}/release`: also accepts `NEW` orders (cancelled without restock)
- `GET /integrations/orders`: orders newest first, filterable by `status` and `updated_since`
- `GET /integrations/orders/{order_id}`: one order with its items and status history; history rows written before T-003 show statuses in the old form (`"OrderStatus.NEW"`), newer ones as `"NEW"`, so readers must accept both
- `GET /integrations/events`: outbox events oldest first, filterable by `since` and `published`
- `GET /integrations/products`: product catalog with current stock
- The `GET` endpoints are read-only and service role only. The two list endpoints (`/orders`, `/events`) are cursor-paginated (`limit` up to 100, `cursor` set to the previous page's `next_cursor`). Responses carry no personal data (no user emails or names).
- Schema snapshot: CI exports the database structure to JSON (`Backend/scripts/export_schema.py`) and uploads it as the `schema-snapshot` artifact on pushes to `main` and on PRs

### User Management (admin only)
- `GET /users`
- `PATCH /users/{user_id}/profile`: Update user profile
- `DELETE /users/{user_id}`
- `PATCH /users/{user_id}/role`

### Products (admin + service)
- `GET /products`
- `POST /products`
- `PATCH /products/{product_id}/stock`
- `GET /products/history`

---

## 🛡️ Data Integrity Rules

- At least one active admin must always exist
- Enforced at API level (business logic) and DB level (PostgreSQL trigger)

---

## 📌 Notes

- Password reset uses a 6-digit code with expiration and attempt limits
- New password must be different from the current password
- Password reset revokes existing refresh tokens
- Soft-deleted users cannot login or access protected endpoints
- Tokens are invalidated if user becomes inactive
- Rate limits return `429` with a `Retry-After` header: login 10/min and forgot-password 3 per 15 min per client IP (read from the `CLIENT_IP_HEADER` setting, default `cf-connecting-ip`; `X-Forwarded-For` is ignored because clients can forge it), order creation 30/min per user. Counters live in memory per instance, so several replicas would need a shared store like Redis. Limits are settings (`RATE_LIMIT_*`); docker-compose raises them for the HTTP test suite.

---

## 🧠 What This Project Demonstrates

- Clean API design with FastAPI
- Real-world RBAC implementation
- Transaction-safe business logic with FOR UPDATE locking
- Defensive programming (API + DB constraints)
- Production-like structure and practices
- Full-stack integration (React frontend + FastAPI backend)
- Operational UX: live metrics, audit trails, CSV exports, role-aware UI

---

## 🧪 Testing Strategy

73 tests, run in CI on every push and pull request.

- **Health and auth (`tests/test_auth.py`):** `/ops/live` and `/ops/ready`, `/auth/me` requires a token, registration with optional profile fields, `/auth/test-email` is removed
- **Password reset (`tests/test_password_reset.py`):** generic response for unknown emails, a reset code is created, exactly one email sent, valid code revokes refresh tokens, wrong code, mismatched and expired codes, new password must differ
- **RBAC and admin safety (`tests/test_rbac.py`):** service and operator restrictions, soft-deleted users cannot log in, the last active admin cannot be deleted, audit rows for role changes and soft deletes
- **Order lifecycle (`tests/test_orders.py`):** happy path (create, reserve, pick, ship), invalid transitions return 409, repeated retry-reserve with no stock returns 409, reserve on a picking order reports the real reason, new audit rows and events carry plain status names
- **Dashboard (`tests/test_dashboard.py`):** status counts match the orders created per status, archived included, and match `/orders/my`; an admin's counts cover every order; `/orders/my` runs the same number of queries for 1 and 6 orders and keeps its values (order, items, last activity, names)
- **Status text (`tests/test_status_text.py`):** every status prints as its plain name and the audit payload uses it; no database
- **Integration orders (`tests/test_integrations.py`):** idempotency on `(source_company, reference)` (retry returns the same order, different items return 409, concurrent retries create one order, missing reference returns 422, UI orders are not deduplicated), insufficient stock moves the order to `FAILED_RESERVATION` and a repeat adds no new audit row, release on `NEW` cancels without restock, an outbox row stays unpublished when the Kafka producer is not started
- **Read endpoints (`tests/test_read_endpoints.py`):** service role only, filters, cursor pagination with no skips or repeats on equal timestamps, unpublished outbox rows visible
- **Rate limiting (`tests/test_rate_limit.py`):** 429 with `Retry-After`, window reset, per-IP and per-user keys, forged `X-Forwarded-For` ignored, client IP logged
- **Kafka resilience (`tests/test_kafka_resilience.py`):** the outbox waits while the producer is down, the producer connects after failed attempts, DB work in the workers runs off the event loop, log lines carry their extra fields
- **Concurrency (`tests/test_concurrency.py`):** 10 identical requests at once, 5 rounds: reserve and cancel change stock exactly once, reserves that all run out of stock mark the order failed once and each answer a clear 409, a refresh token works once (one 200, nine 401)
- **Schema export (`tests/test_schema_export.py`):** the snapshot contains the known structure and is deterministic

Shared helpers and test accounts live in `tests/helpers.py`.

### How tests run

The suite runs against the Postgres container from `docker-compose.yml` (`.env.example` points to it). `tests/test_kafka_resilience.py` and `tests/test_status_text.py` need no database. The schema export tests run only when `SCHEMA_EXPORT_TEST=1` (set in CI). Never run the suite with a `.env` that points to a real database: the tests create and delete data.

---

## 🔧 Future Improvements

- Permission-based access control to replace hardcoded role checks
- Paging for `GET /orders/my`, which returns every visible order at once
- Email notifications for order state transitions

---

## 👤 About

Built solo by **Razvan-Gabriel Dornea**, Backend Developer (Python/FastAPI), 
also built the React frontend end-to-end for this project.

- LinkedIn: [linkedin.com/in/razvan-gabriel-dornea-697579184](https://www.linkedin.com/in/razvan-gabriel-dornea-697579184/)
- GitHub: [@RazvanDRG](https://github.com/RazvanDRG)