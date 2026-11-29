"""Status text written by System 1 is the plain name, e.g. "NEW" (T-003). No database."""
import json

import pytest

from app.models.order import OrderStatus
from app.services.orders_service import write_order_audit_event


class RecordingSession:
    """Fake session: keeps what was added, touches no database."""

    def __init__(self):
        self.added = []

    def add(self, obj):
        self.added.append(obj)


@pytest.mark.parametrize("status", list(OrderStatus))
def test_status_text_is_plain_name(status):
    assert str(status) == status.name
    assert f"{status}" == status.name


def test_audit_event_payload_uses_plain_names():
    db = RecordingSession()

    write_order_audit_event(db, 1, "STATUS_CHANGE", OrderStatus.NEW, OrderStatus.RESERVED)

    assert len(db.added) == 1
    payload = json.loads(db.added[0].payload)
    assert payload["from_status"] == "NEW"
    assert payload["to_status"] == "RESERVED"
