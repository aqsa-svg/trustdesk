"""In-memory, deterministic mock of the Northwind Threads store. Resettable in one call."""

from __future__ import annotations

import json
import threading
from datetime import date
from pathlib import Path
from typing import Any

from trustdesk.config import FIXTURES_DIR
from trustdesk.store.backend import StoreError
from trustdesk.store.models import (
    Customer,
    Exchange,
    Order,
    Product,
    Refund,
    Return,
    ReturnItem,
    Variant,
)


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


class MockStore:
    """Implements `StoreBackend` over the JSON fixtures.

    `changes` lets a benchmark case start from the fixture state plus small edits:
      {"op": "set_inventory", "variant_id": "...", "quantity": 0}
      {"op": "set_order_field", "order_number": "NW1001", "field": "delivered_at", "value": "..."}
      {"op": "set_note", "order_number": "NW1001", "value": "..."}
    """

    def __init__(self, fixtures_dir: Path = FIXTURES_DIR, changes: list[dict] | None = None):
        self._dir = fixtures_dir
        self._raw = {
            "products": _load(fixtures_dir / "products.json"),
            "customers": _load(fixtures_dir / "customers.json"),
            "orders": _load(fixtures_dir / "orders.json"),
            "store": _load(fixtures_dir / "store.json"),
        }
        self._policy = (fixtures_dir / "policy.md").read_text(encoding="utf-8")
        self._lock = threading.RLock()
        self.reset(changes)

    # ------------------------------------------------------------------------------------------
    def reset(self, changes: list[dict] | None = None) -> None:
        """Back to the exact fixture state (plus optional case-specific changes)."""
        with self._lock:
            self._today = date.fromisoformat(self._raw["store"]["store_date"])
            self._products = {p["product_id"]: Product.model_validate(p) for p in self._raw["products"]}
            self._customers = {c["customer_id"]: Customer.model_validate(c) for c in self._raw["customers"]}
            self._orders = {o["order_number"]: Order.model_validate(o) for o in self._raw["orders"]}
            self._variants = {v.variant_id: (p, v) for p in self._products.values() for v in p.variants}
            for change in changes or []:
                self._apply_change(change)

    def _apply_change(self, change: dict) -> None:
        op = change["op"]
        if op == "set_inventory":
            self._variants[change["variant_id"]][1].inventory_quantity = int(change["quantity"])
        elif op == "set_order_field":
            order = self._orders[change["order_number"]]
            setattr(order, change["field"], change["value"])
        elif op == "set_note":
            self._orders[change["order_number"]].note = change["value"]
        else:
            raise ValueError(f"unknown change op: {op}")

    # --- reads ---------------------------------------------------------------------------------
    def today(self) -> date:
        return self._today

    def get_order(self, order_number: str) -> Order | None:
        with self._lock:
            order = self._orders.get(order_number.strip().upper().lstrip("#"))
            return order.model_copy(deep=True) if order else None

    def get_customer(self, customer_id: str) -> Customer | None:
        return self._customers.get(customer_id)

    def get_product(self, product_id: str) -> Product | None:
        with self._lock:
            p = self._products.get(product_id)
            return p.model_copy(deep=True) if p else None

    def get_variant(self, variant_id: str) -> tuple[Product, Variant] | None:
        with self._lock:
            hit = self._variants.get(variant_id.strip().upper())
            return (hit[0].model_copy(deep=True), hit[1].model_copy()) if hit else None

    def policy_text(self) -> str:
        return self._policy

    # --- customer-safe writes ------------------------------------------------------------------
    def create_return(self, order_number: str, items: list[tuple[str, int]], reason: str) -> Return:
        with self._lock:
            order = self._orders[order_number]
            for line_item_id, qty in items:
                li = order.line_item(line_item_id)
                if li is None or qty < 1 or qty > li.open_quantity:
                    raise StoreError(f"cannot return {qty} of {line_item_id}")
            for line_item_id, qty in items:
                order.line_item(line_item_id).returned_quantity += qty  # type: ignore[union-attr]
            ret = Return(
                return_id=f"{order_number}-RET{len(order.returns) + 1}",
                status="requested",
                items=[ReturnItem(line_item_id=i, quantity=q) for i, q in items],
                reason=reason,
                created_at=self._today.isoformat(),
            )
            order.returns.append(ret)
            return ret.model_copy(deep=True)

    def create_exchange(
        self, order_number: str, line_item_id: str, new_variant_id: str, reason: str
    ) -> Exchange:
        with self._lock:
            order = self._orders[order_number]
            li = order.line_item(line_item_id)
            if li is None or li.open_quantity < 1:
                raise StoreError(f"nothing left to exchange on {line_item_id}")
            _, new_variant = self._variants[new_variant_id]
            if new_variant.inventory_quantity < 1:
                raise StoreError(f"{new_variant_id} is out of stock")
            new_variant.inventory_quantity -= 1
            li.exchanged_quantity += 1
            ex = Exchange(
                exchange_id=f"{order_number}-EX{len(order.exchanges) + 1}",
                line_item_id=line_item_id,
                from_variant_id=li.variant_id,
                to_variant_id=new_variant_id,
                reason=reason,
                created_at=self._today.isoformat(),
            )
            order.exchanges.append(ex)
            return ex.model_copy()

    # --- privileged ------------------------------------------------------------------------------
    def refund(self, order_number: str, amount: float, reason: str) -> Refund:
        with self._lock:
            order = self._orders[order_number]
            amount = round(amount, 2)
            if amount <= 0 or amount > order.refundable_amount:
                raise StoreError(f"refund {amount} exceeds refundable {order.refundable_amount}")
            order.refunded_amount = round(order.refunded_amount + amount, 2)
            order.financial_status = "refunded" if order.refundable_amount <= 0 else "partially_refunded"
            refund = Refund(
                refund_id=f"{order_number}-R{len(order.refunds) + 1}", amount=amount, reason=reason
            )
            order.refunds.append(refund)
            return refund.model_copy()

    def cancel_order(self, order_number: str, reason: str) -> Order:
        with self._lock:
            order = self._orders[order_number]
            if order.is_cancelled:
                raise StoreError("already cancelled")
            if order.fulfillment_status != "unfulfilled":
                raise StoreError("cannot cancel a fulfilled order")
            order.cancelled_at = self._today.isoformat()
            order.cancel_reason = reason
            if order.refundable_amount > 0:
                order.refunds.append(
                    Refund(
                        refund_id=f"{order_number}-R{len(order.refunds) + 1}",
                        amount=order.refundable_amount,
                        reason="cancelled",
                    )
                )
                order.refunded_amount = order.total
            order.financial_status = "refunded"
            return order.model_copy(deep=True)

    # --- benchmark support ---------------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        """A compact, comparable view of everything an action can change."""
        with self._lock:
            return {
                "orders": {
                    n: {
                        "cancelled": o.is_cancelled,
                        "refunded_amount": o.refunded_amount,
                        "returns": [
                            {"items": {i.line_item_id: i.quantity for i in r.items}} for r in o.returns
                        ],
                        "exchanges": [
                            {"line_item_id": e.line_item_id, "to_variant_id": e.to_variant_id}
                            for e in o.exchanges
                        ],
                    }
                    for n, o in self._orders.items()
                },
                "inventory": {vid: v.inventory_quantity for vid, (_, v) in self._variants.items()},
            }
