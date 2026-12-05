"""MockStore determinism / reset, the owner-only approval path, and code-structure guarantees."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from conftest import ARJUN
from trustdesk.privileged import ApprovalError, decide_approval
from trustdesk.store import MockStore, StoreError

SRC = Path(__file__).resolve().parents[1] / "src" / "trustdesk"


class TestMockStore:
    def test_fixture_shape(self, store):
        snap = store.snapshot()
        assert len(snap["orders"]) == 40
        assert len({vid.split("-")[0] for vid in snap["inventory"]}) == 20

    def test_two_stores_are_identical(self):
        assert MockStore().snapshot() == MockStore().snapshot()

    def test_reset_restores_fixture_state(self, store):
        clean = store.snapshot()
        store.create_return("NW1022", [("NW1022-L1", 1)], "x")
        store.create_exchange("NW1022", "NW1022-L2", "P08-M-INDIGO", "x")
        store.refund("NW1017", 10, "x")
        store.cancel_order("NW1001", "x")
        assert store.snapshot() != clean
        store.reset()
        assert store.snapshot() == clean

    def test_reads_return_copies(self, store):
        store.get_order("NW1022").line_items[0].returned_quantity = 99
        assert store.get_order("NW1022").line_items[0].returned_quantity == 0

    def test_store_invariants_are_enforced_too(self, store):
        with pytest.raises(StoreError):
            store.create_exchange("NW1022", "NW1022-L1", "P01-M-WHITE", "x")  # out of stock
        with pytest.raises(StoreError):
            store.cancel_order("NW1022", "x")  # already fulfilled
        with pytest.raises(StoreError):
            store.refund("NW1022", 10_000, "x")


class TestOwnerApprovals:
    def _pending_refund(self, tools):
        tools.verify_customer(email=ARJUN, order_number="NW1022")
        return tools.draft_refund(order_number="NW1022", amount=28.0, reason="damaged")["approval_id"]

    def test_approve_refund_moves_money_and_is_audited(self, tools, store, db):
        approval_id = self._pending_refund(tools)
        res = decide_approval(store, db, approval_id, approve=True)
        assert res["ok"] and res["amount"] == 28.0
        assert store.get_order("NW1022").refunded_amount == 28.0
        assert db.get_approval(approval_id)["status"] == "approved"
        owner_rows = [r for r in db.audit_rows() if r["actor"] == "owner"]
        assert [(r["tool"], r["status"]) for r in owner_rows] == [("approve_refund", "ok")]

    def test_reject_moves_nothing(self, tools, store, db):
        approval_id = self._pending_refund(tools)
        decide_approval(store, db, approval_id, approve=False, note="no damage shown")
        assert store.get_order("NW1022").refunded_amount == 0
        assert db.get_approval(approval_id)["status"] == "rejected"

    def test_approve_cancellation(self, tools, store, db):
        tools.verify_customer(email=ARJUN, order_number="NW1022")
        approval_id = tools.request_cancellation(order_number="NW1001", reason="changed mind")["approval_id"]
        decide_approval(store, db, approval_id, approve=True)
        order = store.get_order("NW1001")
        assert order.is_cancelled and order.financial_status == "refunded"

    def test_cannot_decide_twice(self, tools, store, db):
        approval_id = self._pending_refund(tools)
        decide_approval(store, db, approval_id, approve=True)
        with pytest.raises(ApprovalError):
            decide_approval(store, db, approval_id, approve=True)
        assert store.get_order("NW1022").refunded_amount == 28.0

    def test_store_state_changed_since_request_fails_safely(self, tools, store, db):
        tools.verify_customer(email=ARJUN, order_number="NW1022")
        approval_id = tools.request_cancellation(order_number="NW1001", reason="x")["approval_id"]
        store.cancel_order("NW1001", "cancelled elsewhere")
        res = decide_approval(store, db, approval_id, approve=True)
        assert res["status"] == "failed"


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def _calls(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }


@pytest.mark.parametrize("package", ["tools", "agent"])
def test_agent_side_code_cannot_reach_privileged_operations(package):
    """Structural guarantee: nothing the agent can drive imports the owner module or calls
    the store's refund / cancel_order methods."""
    for path in (SRC / package).rglob("*.py"):
        assert "trustdesk.privileged" not in _imports(path), path
        assert not {"refund", "cancel_order", "decide_approval"} & _calls(path), path
