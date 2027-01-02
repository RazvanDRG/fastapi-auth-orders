"""Prometheus metrics name the route of each request (T-005)."""
import re
import uuid

import httpx

from app.core.roles import Roles
from tests.helpers import BASE_URL, auth_headers, ensure_user_with_role, login_access_token, wait_api

PASS = "Pass1234!"


def test_metrics_use_route_templates_as_handler():
    wait_api()
    email = f"admin_metrics_{uuid.uuid4().hex[:8]}@example.com"
    ensure_user_with_role(email, PASS, Roles.ADMIN)
    headers = auth_headers(login_access_token(email, PASS))

    r = httpx.get(f"{BASE_URL}/orders/999999999", headers=headers, timeout=10)
    assert r.status_code == 404, r.text
    # A request is counted after it ends, so /metrics shows up only on the second read.
    r = httpx.get(f"{BASE_URL}/metrics", headers=headers, timeout=10)
    assert r.status_code == 200, r.text

    r = httpx.get(f"{BASE_URL}/metrics", headers=headers, timeout=10)
    assert r.status_code == 200, r.text

    # The counter the admin Metrics page reads.
    handlers = set(re.findall(r'^http_requests_total\{.*?handler="([^"]*)"', r.text, re.MULTILINE))
    assert "/orders/{order_id}" in handlers, handlers
    assert "/metrics" in handlers, handlers


def test_metrics_401_is_readable_by_the_site():
    # Without CORS headers the browser hides the 401, so the page cannot renew its session (T-006).
    wait_api()
    origin = "http://localhost:5173"

    for auth in ({}, auth_headers("invalid")):
        r = httpx.get(f"{BASE_URL}/metrics", headers={"Origin": origin, **auth}, timeout=10)
        assert r.status_code == 401, r.text
        assert r.headers.get("access-control-allow-origin") == origin, (auth, dict(r.headers))
