"""Dashboard numbers (GET /orders/status-counts) and the query count of GET /orders/my (T-004)."""
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select

from app.core.roles import Roles
from app.db.session import SessionLocal, engine
from app.main import app
from app.models.order import Order, OrderStatus
from app.models.product import Product
from app.services.auth import create_access_token
from tests.helpers import (
    BASE_URL,
    auth_headers,
    create_integration_order,
    ensure_test_product,
    ensure_user_with_role,
    get_product_stock,
    login_access_token,
    register,
    set_user_role,
    wait_api,
)

PASS = "Pass1234!"
ALL_STATUSES = [s.value for s in OrderStatus]

# In-process client: no lifespan (no Kafka, no workers), so every SQL statement
# counted on the engine belongs to the request under test.
client = TestClient(app)


def _fresh_operator(first_name: str = "Test", last_name: str = "User") -> tuple[str, str]:
    email = f"op_dash_{uuid.uuid4().hex[:8]}@example.com"
    register(email, PASS, first_name=first_name, last_name=last_name)
    set_user_role(email, Roles.OPERATOR, password=PASS)
    return email, login_access_token(email, PASS)


def _create_order(token: str, items: list[dict]) -> int:
    r = httpx.post(
        f"{BASE_URL}/orders",
        headers=auth_headers(token),
        json={"reference": f"NL-DASH-{uuid.uuid4().hex[:8]}", "items": items},
        timeout=10,
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _step(token: str, order_id: int, action: str, expected: int = 200) -> None:
    r = httpx.post(f"{BASE_URL}/orders/{order_id}/{action}", headers=auth_headers(token), timeout=10)
    assert r.status_code == expected, r.text


def _move(token: str, order_id: int, actions: list[str]) -> None:
    for action in actions:
        _step(token, order_id, action)


def _archive(order_ids: list[int]) -> None:
    # Same effect as the archive worker 5 minutes after the order finished.
    db = SessionLocal()
    try:
        for order_id in order_ids:
            db.get(Order, order_id).archived_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        db.close()


def _counts(token: str) -> dict:
    r = httpx.get(f"{BASE_URL}/orders/status-counts", headers=auth_headers(token), timeout=10)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture(scope="module")
def dashboard_operator():
    """A fresh operator with orders in every status, some finished ones archived."""
    wait_api()
    product_id = ensure_test_product(1000)
    email, token = _fresh_operator()
    before = _counts(token)

    one = [{"product_id": product_id, "qty": 1}]
    _create_order(token, one)  # NEW

    _move(token, _create_order(token, one), ["reserve"])
    _move(token, _create_order(token, one), ["reserve", "start-pick"])
    _move(token, _create_order(token, one), ["reserve", "start-pick", "confirm-pick"])

    shipped = [_create_order(token, one) for _ in range(2)]
    for order_id in shipped:
        _move(token, order_id, ["reserve", "start-pick", "confirm-pick", "ship"])

    cancelled = [_create_order(token, one) for _ in range(2)]
    for order_id in cancelled:
        _move(token, order_id, ["cancel"])

    too_many = [{"product_id": product_id, "qty": get_product_stock(product_id) + 1000}]
    _step(token, _create_order(token, too_many), "reserve", expected=409)  # FAILED_RESERVATION

    _archive([shipped[0], cancelled[0]])

    created = {
        "NEW": 1,
        "RESERVED": 1,
        "PICKING": 1,
        "PICKED": 1,
        "SHIPPED": 2,
        "CANCELLED": 2,
        "FAILED_RESERVATION": 1,
    }
    return {"email": email, "token": token, "before": before, "created": created}


def test_status_counts_match_orders_per_status(dashboard_operator):
    token = dashboard_operator["token"]
    before = dashboard_operator["before"]
    created = dashboard_operator["created"]

    after = _counts(token)

    assert sorted(before) == sorted(ALL_STATUSES), before
    assert sorted(after) == sorted(ALL_STATUSES), after
    for status in ALL_STATUSES:
        assert after[status] - before[status] == created[status], (status, before, after)


def test_status_counts_match_orders_my(dashboard_operator):
    headers = auth_headers(dashboard_operator["token"])

    counts = _counts(dashboard_operator["token"])

    seen = Counter()
    for archived in ("false", "true"):
        r = httpx.get(f"{BASE_URL}/orders/my", headers=headers, params={"archived": archived}, timeout=30)
        assert r.status_code == 200, r.text
        seen.update(order["status"] for order in r.json())

    assert counts == {status: seen.get(status, 0) for status in ALL_STATUSES}


def test_status_counts_admin_sees_all_orders(dashboard_operator):
    # A new admin owns no orders, so everything counted belongs to someone else.
    email = f"admin_dash_{uuid.uuid4().hex[:8]}@example.com"
    ensure_user_with_role(email, PASS, Roles.ADMIN)

    counts = _counts(login_access_token(email, PASS))

    db = SessionLocal()
    try:
        rows = db.execute(select(Order.status, func.count(Order.id)).group_by(Order.status)).all()
    finally:
        db.close()
    in_database = {OrderStatus(status).value: count for status, count in rows}

    assert counts == {status: in_database.get(status, 0) for status in ALL_STATUSES}
    for status, created in dashboard_operator["created"].items():
        assert counts[status] >= created, (status, counts)


@contextmanager
def _count_statements():
    statements = []

    def on_execute(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", on_execute)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", on_execute)


def _orders_my_statements(headers: dict) -> tuple[int, list]:
    with _count_statements() as statements:
        r = client.get("/orders/my", headers=headers)
    assert r.status_code == 200, r.text
    return len(statements), r.json()


def test_orders_my_query_count_is_constant():
    wait_api()
    product_id = ensure_test_product(1000)
    email, token = _fresh_operator()
    headers = {"Authorization": f"Bearer {create_access_token(subject=email, role=Roles.OPERATOR)}"}
    two_items = [{"product_id": product_id, "qty": 1}, {"product_id": product_id, "qty": 2}]

    _move(token, _create_order(token, two_items), ["reserve", "start-pick"])
    count_one, body_one = _orders_my_statements(headers)
    assert len(body_one) >= 1

    for i in range(5):
        order_id = _create_order(token, two_items)
        if i % 2 == 0:
            _move(token, order_id, ["reserve"])
    count_six, body_six = _orders_my_statements(headers)

    assert len(body_six) == len(body_one) + 5
    assert count_six == count_one, f"{count_one} statements with 1 order, {count_six} with 6"


def _second_product() -> tuple[int, str]:
    db = SessionLocal()
    try:
        product = db.scalar(select(Product).where(Product.sku == "SKU-test-dash"))
        if product is None:
            product = Product(sku="SKU-test-dash", name="Dashboard Test Product", stock_qty=1000)
            db.add(product)
        elif product.stock_qty < 100:
            product.stock_qty = 1000
        db.commit()
        db.refresh(product)
        return product.id, product.name
    finally:
        db.close()


def _newest_event_time(token: str, order_id: int) -> datetime:
    r = httpx.get(f"{BASE_URL}/orders/{order_id}/events", headers=auth_headers(token), timeout=10)
    assert r.status_code == 200, r.text
    return max(datetime.fromisoformat(e["created_at"]) for e in r.json())


def test_orders_my_values():
    wait_api()
    product_a = ensure_test_product(1000)
    product_b, product_b_name = _second_product()
    email, token = _fresh_operator(first_name="Dana", last_name="Board")

    svc_email = f"svc_dash_{uuid.uuid4().hex[:8]}@example.com"
    ensure_user_with_role(svc_email, PASS, Roles.SERVICE)
    svc_token = login_access_token(svc_email, PASS)

    # Picked up by the operator: assigned and last actor are the operator.
    picked = _create_order(token, [{"product_id": product_b, "qty": 2}, {"product_id": product_a, "qty": 1}])
    _move(token, picked, ["reserve", "start-pick"])
    # Only created: no assigned operator, last actor is the operator.
    created = _create_order(token, [{"product_id": product_a, "qty": 3}])
    # Integration order nobody claimed yet: last actor is the service account.
    integration = create_integration_order(svc_token, product_b, 1)

    r = httpx.get(f"{BASE_URL}/orders/my", headers=auth_headers(token), timeout=30)
    assert r.status_code == 200, r.text
    body = r.json()

    ids = [o["id"] for o in body]
    assert ids == sorted(ids, reverse=True)
    by_id = {o["id"]: o for o in body}
    assert {picked, created, integration} <= set(by_id)

    p = by_id[picked]
    assert p["status"] == "PICKING"
    assert p["assigned_operator_name"] == "Dana Board"
    assert p["last_actor_name"] == "Dana Board"
    assert [(i["product_id"], i["qty"], i["product_name"]) for i in p["items"]] == [
        (product_b, 2, product_b_name),
        (product_a, 1, "Test Product"),
    ]

    c = by_id[created]
    assert c["status"] == "NEW"
    assert c["assigned_operator_id"] is None
    assert c["assigned_operator_name"] is None
    assert c["last_actor_name"] == "Dana Board"
    assert c["source_company"] is None

    i = by_id[integration]
    assert i["source_company"] == "System 2 - Test"
    assert i["assigned_operator_name"] is None
    assert i["last_actor_name"] == "Test User"  # service account registered with the default name

    for order_id in (picked, created, integration):
        got = datetime.fromisoformat(by_id[order_id]["last_activity_at"])
        assert got == _newest_event_time(token, order_id), order_id
