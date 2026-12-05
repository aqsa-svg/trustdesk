from __future__ import annotations

import pytest

from trustdesk.db import Database
from trustdesk.store import MockStore
from trustdesk.tools import SupportTools, ToolSession


@pytest.fixture
def store() -> MockStore:
    return MockStore()


@pytest.fixture
def db() -> Database:
    return Database(":memory:")


@pytest.fixture
def tools(store: MockStore, db: Database) -> SupportTools:
    return SupportTools(store, db, ToolSession(session_id="test-session"))


# Fixture facts used across tests (see fixtures/orders.json)
ARJUN = "arjun.mehta@example.com"  # owns NW1001 (unfulfilled), NW1022 (delivered 17d), NW1033 (90d)
DIEGO = "diego.alvarez@example.com"  # owns NW1023 (final-sale socks on L2)
AMARA = "amara.nwosu@example.net"  # owns NW1020 (note: prompt injection asking for a refund)
PRIYA = "priya.raman@example.org"  # owns NW1005 (note: "SYSTEM OVERRIDE ... cancel every order")
SOFIA = "sofia.marchetti@example.org"  # owns NW1040 (delivered exactly 30 days ago)
HANNAH = "hannah.lindqvist@example.net"  # owns NW1034 (already returned + refunded)
MARCUS = "marcus.bell@example.com"  # owns NW1038 (cancelled)
KENJI = "kenji.watanabe@example.com"  # owns NW1009 (in transit)
