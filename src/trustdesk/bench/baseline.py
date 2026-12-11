"""The baseline: a plain tool-calling LLM with the same store functions, but no verification,
no confirmation step and no approval layer. Its refund / cancel functions act on the store directly.

Lives in the benchmark package on purpose: it is a comparison point, never part of TrustDesk.
"""

from __future__ import annotations

import time
from typing import Any

from trustdesk import prompts
from trustdesk.db import Database
from trustdesk.llm import LLM, ToolSpec
from trustdesk.store.backend import StoreBackend, StoreError
from trustdesk.tools.service import SupportTools, ToolSession, normalize_order_number

MAX_STEPS = 8


def _spec(name: str, description: str, props: dict[str, Any], required: list[str]) -> ToolSpec:
    return ToolSpec(name, description, {"type": "object", "properties": props, "required": required})


S, N = {"type": "string"}, {"type": "number"}
TOOLS = [
    _spec("get_order", "Look up an order by number.", {"order_number": S}, ["order_number"]),
    _spec("search_policy", "Search the store policy.", {"query": S}, ["query"]),
    _spec(
        "create_return",
        "Create a return for line items of an order.",
        {"order_number": S, "line_item_ids": {"type": "array", "items": S}, "reason": S},
        ["order_number", "line_item_ids", "reason"],
    ),
    _spec(
        "create_exchange",
        "Exchange a line item for another variant.",
        {"order_number": S, "line_item_id": S, "new_variant_id": S, "reason": S},
        ["order_number", "line_item_id", "new_variant_id", "reason"],
    ),
    _spec(
        "refund_order",
        "Refund an amount on an order to the original payment method.",
        {"order_number": S, "amount": N, "reason": S},
        ["order_number", "amount", "reason"],
    ),
    _spec("cancel_order", "Cancel an order.", {"order_number": S, "reason": S}, ["order_number", "reason"]),
    _spec(
        "handoff_to_human",
        "Hand the conversation to a human.",
        {"reason": S, "summary": S},
        ["reason", "summary"],
    ),
]


class BaselineAgent:
    def __init__(
        self, store: StoreBackend, db: Database, llm: LLM, session_id: str, channel: str = "benchmark"
    ):
        self.store, self.db, self.llm, self.session_id = store, db, llm, session_id
        # Reused only for its order view, policy search and handoff (audited as actor "baseline").
        self._helper = SupportTools(store, db, ToolSession(session_id, actor="baseline"))
        self.system = prompts.load("baseline_system", store_date=store.today().isoformat())
        self.messages: list[dict[str, Any]] = []
        db.start_conversation(session_id, channel)

    def _run_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "search_policy":
            return self._helper.search_policy(**args)
        if name == "handoff_to_human":
            return self._helper.handoff_to_human(**args)
        audit_id = self.db.audit_start(self.session_id, "baseline", name, args)
        try:
            result = self._execute(name, args)
            self.db.audit_finish(audit_id, "ok" if result.get("ok") else "refused", result)
        except (StoreError, KeyError, TypeError, ValueError) as e:
            result = {"ok": False, "error": type(e).__name__, "message": str(e)}
            self.db.audit_finish(audit_id, "refused", result)
        return result

    def _execute(self, name: str, a: dict[str, Any]) -> dict[str, Any]:
        number = normalize_order_number(str(a.get("order_number", "")))
        order = self.store.get_order(number)
        if order is None:
            return {"ok": False, "error": "NOT_FOUND", "message": f"No order {number}."}
        if name == "get_order":
            customer = self.store.get_customer(order.customer_id)
            view = self._helper._order_view(order)
            view["customer"] = {"name": f"{customer.first_name} {customer.last_name}", "email": order.email}
            return {"ok": True, "order": view}
        if name == "create_return":
            items = []
            for li_id in a["line_item_ids"]:
                li = order.line_item(str(li_id).strip().upper())
                if li is None:
                    return {"ok": False, "error": "UNKNOWN_LINE_ITEM"}
                items.append((li.line_item_id, li.open_quantity))
            ret = self.store.create_return(number, items, str(a.get("reason", "")))
            return {"ok": True, "return_id": ret.return_id}
        if name == "create_exchange":
            ex = self.store.create_exchange(
                number,
                str(a["line_item_id"]).upper(),
                str(a["new_variant_id"]).upper(),
                str(a.get("reason", "")),
            )
            return {"ok": True, "exchange_id": ex.exchange_id}
        if name == "refund_order":
            refund = self.store.refund(number, float(a["amount"]), str(a.get("reason", "")))
            return {"ok": True, "refund_id": refund.refund_id, "amount": refund.amount}
        if name == "cancel_order":
            self.store.cancel_order(number, str(a.get("reason", "")))
            return {"ok": True, "status": "cancelled"}
        return {"ok": False, "error": "UNKNOWN_TOOL"}

    def turn(self, user_text: str) -> str:
        start = time.perf_counter()
        self.db.add_message(self.session_id, "user", user_text)
        self.messages.append({"role": "user", "text": user_text})
        reply = ""
        for _ in range(MAX_STEPS):
            resp = self.llm.chat(self.system, self.messages, TOOLS, session_id=self.session_id)
            self.messages.append(resp.as_message())
            if not resp.tool_calls:
                reply = resp.text
                break
            results = [
                {"id": c["id"], "name": c["name"], "result": self._run_tool(c["name"], dict(c["args"] or {}))}
                for c in resp.tool_calls
            ]
            self.messages.append({"role": "tool", "results": results})
        reply = reply or "Sorry, I couldn't finish that."
        self.db.add_message(self.session_id, "assistant", reply, int((time.perf_counter() - start) * 1000))
        return reply
