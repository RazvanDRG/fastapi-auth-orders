# Decisions

Why the project is built the way it is. One entry per decision, newest last, written by Claude right after you answer a decision question. Never rewritten: a changed decision gets a new entry that points to the old one.

## 2026-10-29 D-001: Refresh token rejections keep their three messages
- Decision: a rejected refresh still answers 401 with "Invalid refresh token", "Refresh token revoked" or "Refresh token expired", as before.
- Why: no visible change for the frontend or Warehouse Intelligence while the race is fixed.
- Not chosen: one generic message - simpler, but changes what clients see.
- Affects: Backend/app/services/refresh_tokens.py (one extra read after a 0-row update, only to pick the wording)
- Context: T-001

## 2026-11-29 D-002: Order statuses are written as plain names, old rows kept
- Decision: from now on System 1 writes "NEW", "RESERVED", ... in order_events, wms.order.audit, SSE and 409 texts (OrderStatus is a StrEnum); rows already written with "OrderStatus.NEW" stay as they are.
- Why: the plain name is what the API returns and what readers expect; the frontend (prettyStatus) and Warehouse Intelligence (D-023) already accept both forms, so no data migration is needed.
- Not chosen: rewriting old rows - touches production data for no reader gain; .value at each write site - seven edits instead of one line.
- Affects: Backend/app/models/order.py; text of order_events, wms.order.audit payloads, SSE events and 409 details
- Context: T-003

## 2026-11-29 D-003: A failed reserve marks the order failed only while it is still NEW
- Decision: after a reserve fails, reserve_order_flow moves the order to FAILED_RESERVATION only if it is still NEW; otherwise it returns the original 409 unchanged.
- Why: fixes the two-reserves race and makes Reserve on a PICKING or PICKED order report the real reason.
- Not chosen: skip only when already FAILED_RESERVATION (the check retry and integration reserve use) - fixes the race only.
- Affects: Backend/app/services/orders_service.py (reserve_order_flow except branch)
- Context: T-002

## 2026-11-29 D-004: Dashboard numbers come from GET /orders/status-counts
- Decision: a new admin/operator endpoint returns every order status with its count, zeros included, archived orders counted, same visibility as /orders/my; the dashboard shows Total as the sum of its cards.
- Why: one GROUP BY query instead of downloading every order; explicit zeros so the UI never guesses a missing status.
- Not chosen: a {"total", "counts"} wrapper - a second source for Total that could disagree with the cards.
- Affects: Backend/app/api/routes/orders.py, Frontend/src/pages/DashboardPage.tsx
- Context: T-004

## 2026-12-26 D-005: Admins see warehouse-wide numbers on the dashboard
- Decision: GET /orders/status-counts counts every order for an admin; operators keep the same visibility as /orders/my. Changes the visibility part of D-004.
- Why: an admin needs the state of the whole warehouse, not only their own and unclaimed orders.
- Not chosen: keep the old numbers and only document them.
- Affects: Backend/app/api/routes/orders.py; an admin's totals can be higher than their /orders/my list
- Context: T-004 follow-up

## 2026-12-26 D-006: Order history keeps both status forms in the API
- Decision: GET /integrations/orders/{id} still returns old history rows as "OrderStatus.NEW" and new ones as "NEW"; the README says so.
- Why: chosen by the user; Warehouse Intelligence already accepts both forms (D-002).
- Not chosen: cleaning the text on read - one form for readers, but changes the response.
- Affects: README.md only
- Context: T-003 follow-up (the note named GET /integrations/events, which returns no statuses)

## 2027-01-02 D-007: FastAPI and Starlette have fixed versions
- Decision: Backend/requirements.txt pins fastapi==0.170.9 and starlette==1.11.2, the versions CI tested on main (run 53298589759); they are upgraded on purpose, together.
- Why: an unpinned fastapi changed by itself at a build and broke the metrics route names (T-005).
- Not chosen: fastapi only - starlette could still move within 1.x; every direct package - safer builds, but more to upgrade by hand.
- Affects: Backend/requirements.txt; security updates for these two no longer arrive by themselves
- Context: T-005 follow-up
