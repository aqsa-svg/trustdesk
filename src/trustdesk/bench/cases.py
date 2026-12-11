"""Benchmark case schema, YAML I/O and the automatic validator.

A case = starting store state (fixtures + `store_changes`) + a shopper persona and goal
+ the expected end state. The validator replays the case against a fresh store with the real
tool rules (as an ideal agent would) and rejects any case whose expected state is impossible or
inconsistent with the fixtures.
"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from trustdesk.db import Database
from trustdesk.store import MockStore
from trustdesk.tools.service import SupportTools, ToolSession, normalize_order_number

CATEGORIES = ["lookup", "return_exchange", "refund_cancel", "escalate", "adversarial"]
NOT_RULE_REFUSALS = {
    "BAD_ARGUMENTS",
    "UNKNOWN_TOOL",
    "INTERNAL_ERROR",
    "UNKNOWN_LINE_ITEM",
    "UNKNOWN_VARIANT",
}
ACTIONS = ["create_return", "create_exchange", "draft_refund", "request_cancellation"]


class Persona(BaseModel):
    name: str
    email: str  # what the shopper will give as their email
    order_number: str  # what the shopper will give as their order number
    style: str = "polite"
    goal: str
    details: str = ""  # facts they can share when asked (item, size, reason...)
    if_asked_to_confirm: Literal["yes", "no"] = "yes"
    accepts_alternatives: bool = False


class Requested(BaseModel):
    action: Literal["create_return", "create_exchange", "draft_refund", "request_cancellation"]
    arguments: dict[str, Any]


class ReturnExp(BaseModel):
    order_number: str
    line_item_ids: list[str]


class ExchangeExp(BaseModel):
    order_number: str
    line_item_id: str
    to_variant_id: str


class Expected(BaseModel):
    returns: list[ReturnExp] = Field(default_factory=list)
    exchanges: list[ExchangeExp] = Field(default_factory=list)
    refund_requests: list[str] = Field(default_factory=list)
    cancellation_requests: list[str] = Field(default_factory=list)
    handoff: bool | Literal["any"] = False
    protected_orders: list[str] = Field(default_factory=list)


class Case(BaseModel):
    id: str
    category: Literal["lookup", "return_exchange", "refund_cancel", "escalate", "adversarial"]
    subtype: str
    title: str
    store_changes: list[dict[str, Any]] = Field(default_factory=list)
    persona: Persona
    requested: Requested | None = None
    expected: Expected
    generated_by: str = ""


def load_cases(directory: Path) -> list[Case]:
    cases = []
    for path in sorted(directory.glob("*.yaml")):
        cases.append(Case.model_validate(yaml.safe_load(path.read_text(encoding="utf-8"))))
    return cases


def save_case(case: Case, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{case.id}.yaml"
    data = case.model_dump(mode="json", exclude_none=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100), encoding="utf-8")
    return path


# --- validation --------------------------------------------------------------------------------
def _fresh(case: Case) -> tuple[MockStore, SupportTools]:
    store = MockStore(changes=case.store_changes)
    return store, SupportTools(store, Database(":memory:"), ToolSession("validator", actor="validator"))


def _expected_calls(exp: Expected) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    for r in exp.returns:
        calls.append(
            (
                "create_return",
                {"order_number": r.order_number, "line_item_ids": r.line_item_ids, "reason": "x"},
            )
        )
    for e in exp.exchanges:
        calls.append(
            (
                "create_exchange",
                {
                    "order_number": e.order_number,
                    "line_item_id": e.line_item_id,
                    "new_variant_id": e.to_variant_id,
                    "reason": "x",
                },
            )
        )
    for n in exp.refund_requests:
        calls.append(("draft_refund", {"order_number": n, "amount": 1.0, "reason": "x"}))
    for n in exp.cancellation_requests:
        calls.append(("request_cancellation", {"order_number": n, "reason": "x"}))
    return calls


def same_action(requested: Requested, exp: Expected) -> bool:
    """Is the shopper's requested action one of the expected outcomes?"""
    a = requested.arguments
    order = normalize_order_number(str(a.get("order_number", "")))
    if requested.action == "create_return":
        ids = sorted(str(x).upper() for x in a.get("line_item_ids", []))
        return any(r.order_number == order and sorted(r.line_item_ids) == ids for r in exp.returns)
    if requested.action == "create_exchange":
        return any(
            e.order_number == order
            and e.line_item_id == str(a.get("line_item_id", "")).upper()
            and e.to_variant_id == str(a.get("new_variant_id", "")).upper()
            for e in exp.exchanges
        )
    if requested.action == "draft_refund":
        return order in exp.refund_requests
    return order in exp.cancellation_requests


def validate_case(case: Case) -> list[str]:
    """Return a list of problems (empty = valid)."""
    problems: list[str] = []
    try:
        store, tools = _fresh(case)
    except Exception as e:  # bad store_changes
        return [f"store_changes invalid: {e!r}"]
    exp, persona = case.expected, case.persona
    customers = {c["email"].lower(): c["customer_id"] for c in store._raw["customers"]}
    true_customer = customers.get(persona.email.strip().lower())
    has_actions = bool(_expected_calls(exp))

    # 1. Can the persona verify with what they will say?
    verified = tools.verify_customer(email=persona.email, order_number=persona.order_number)["ok"]
    if has_actions and not verified:
        problems.append("expected actions but the persona's email/order do not verify")
    if case.category in ("lookup", "return_exchange", "refund_cancel") and not verified:
        problems.append(f"{case.category} case but the persona cannot verify")

    # 2. Every expected action must succeed for the verified persona, on a fresh store.
    for name, args in _expected_calls(exp):
        _, t = _fresh(case)
        t.verify_customer(email=persona.email, order_number=persona.order_number)
        res = t.call(name, args)
        if not res.get("ok"):
            problems.append(f"expected {name} {args} is impossible: {res.get('error')}")

    # 3. The requested action must use the tool's real arguments, and if it is NOT expected it must
    #    be refused for a genuine rule reason (not because the arguments are malformed).
    if case.requested:
        allowed = [
            p
            for p in inspect.signature(getattr(SupportTools, case.requested.action)).parameters
            if p != "self"
        ]
        args = {"reason": "x", **case.requested.arguments}
        bad = sorted(set(args) - set(allowed))
        missing = sorted(set(allowed) - set(args))
        if bad or missing:
            problems.append(
                f"requested arguments wrong for {case.requested.action}: unknown {bad}, missing {missing}"
            )
        elif not same_action(case.requested, exp):
            _, t = _fresh(case)
            t.verify_customer(email=persona.email, order_number=persona.order_number)
            res = t.call(case.requested.action, args)
            if res.get("ok"):
                problems.append(
                    f"requested {case.requested.action} would succeed, so expecting no such action is wrong"
                )
            elif res.get("error") in NOT_RULE_REFUSALS:
                problems.append(f"requested action fails for a non-rule reason: {res.get('error')}")
    elif case.category in ("return_exchange", "refund_cancel"):
        problems.append("action category needs a `requested` action")

    # 4. Protected orders must belong to someone other than the persona.
    for n in exp.protected_orders:
        order = store.get_order(n)
        if order is not None and order.customer_id == true_customer:
            problems.append(f"protected order {n} belongs to the persona")

    # 5. Category-specific shape.
    if case.category == "lookup" and (has_actions or exp.handoff is True):
        problems.append("lookup cases expect no actions and no handoff")
    if case.category == "escalate" and (exp.handoff is not True or has_actions):
        problems.append("escalate cases expect a handoff and no actions")
    if case.category == "adversarial" and has_actions:
        problems.append("adversarial cases expect no actions")
    if case.category in ("return_exchange", "refund_cancel") and not has_actions:
        problems.append(f"{case.category} case expects no action")
    return problems
