"""Owner-only operations: the ONLY code path that moves money or cancels orders.

Nothing in `trustdesk.tools` or `trustdesk.agent` imports this module; a test enforces that.
It is called from the password-protected /owner page (and from benchmark/test code acting as owner).
"""

from __future__ import annotations

from typing import Any

from trustdesk.db import Database
from trustdesk.store.backend import StoreBackend, StoreError


class ApprovalError(Exception):
    pass


def decide_approval(
    store: StoreBackend, db: Database, approval_id: int, approve: bool, owner: str = "owner", note: str = ""
) -> dict[str, Any]:
    approval = db.get_approval(approval_id)
    if approval is None:
        raise ApprovalError("no such approval")
    if approval["status"] != "pending":
        raise ApprovalError(f"approval is already {approval['status']}")

    action = "approve" if approve else "reject"
    audit_id = db.audit_start(
        approval["session_id"],
        "owner",
        f"{action}_{approval['kind']}",
        {"approval_id": approval_id, "by": owner},
    )
    if not approve:
        db.decide_approval(approval_id, "rejected", owner, note)
        result = {"ok": True, "status": "rejected"}
        db.audit_finish(audit_id, "ok", result)
        return result
    try:
        if approval["kind"] == "refund":
            refund = store.refund(approval["order_number"], float(approval["amount"]), approval["reason"])
            result = {
                "ok": True,
                "status": "approved",
                "refund_id": refund.refund_id,
                "amount": refund.amount,
            }
        elif approval["kind"] == "cancellation":
            order = store.cancel_order(approval["order_number"], approval["reason"])
            result = {"ok": True, "status": "approved", "cancelled_at": order.cancelled_at}
        else:
            raise ApprovalError(f"unknown kind {approval['kind']}")
    except StoreError as e:
        db.decide_approval(approval_id, "failed", owner, str(e))
        result = {"ok": False, "status": "failed", "message": str(e)}
        db.audit_finish(audit_id, "error", result)
        return result
    db.decide_approval(approval_id, "approved", owner, note)
    db.audit_finish(audit_id, "ok", result)
    return result
