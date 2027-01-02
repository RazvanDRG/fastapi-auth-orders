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
