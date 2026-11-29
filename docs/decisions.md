# Decisions

Why the project is built the way it is. One entry per decision, newest last, written by Claude right after you answer a decision question. Never rewritten: a changed decision gets a new entry that points to the old one.

## 2026-10-29 D-001: Refresh token rejections keep their three messages
- Decision: a rejected refresh still answers 401 with "Invalid refresh token", "Refresh token revoked" or "Refresh token expired", as before.
- Why: no visible change for the frontend or Warehouse Intelligence while the race is fixed.
- Not chosen: one generic message - simpler, but changes what clients see.
- Affects: Backend/app/services/refresh_tokens.py (one extra read after a 0-row update, only to pick the wording)
- Context: T-001

## 2026-11-29 D-003: Order statuses are written as plain names, old rows kept
- Decision: from now on System 1 writes "NEW", "RESERVED", ... in order_events, wms.order.audit, SSE and 409 texts (OrderStatus is a StrEnum); rows already written with "OrderStatus.NEW" stay as they are.
- Why: the plain name is what the API returns and what readers expect; the frontend (prettyStatus) and Warehouse Intelligence (D-023) already accept both forms, so no data migration is needed.
- Not chosen: rewriting old rows - touches production data for no reader gain; .value at each write site - seven edits instead of one line.
- Affects: Backend/app/models/order.py; text of order_events, wms.order.audit payloads, SSE events and 409 details
- Context: T-003
