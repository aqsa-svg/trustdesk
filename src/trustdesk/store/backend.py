"""The interface every store implementation provides.

The agent and the tools only ever talk to a `StoreBackend`, so a real Shopify connection can be
added later as another implementation without touching either of them.

Two groups of methods:
- **Customer-safe writes** (`create_return`, `create_exchange`): the tools may call these after
  their own policy checks.
- **Privileged money moves** (`refund`, `cancel_order`): only `trustdesk.privileged` calls these,
  after the store owner approves. No agent tool has access to them.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Protocol

from trustdesk.store.models import Customer, Exchange, Order, Product, Refund, Return, Variant


class StoreError(Exception):
    """An invariant the store itself refuses to break (defence in depth behind the tool checks)."""


class StoreBackend(Protocol):
    # --- reads -------------------------------------------------------------------------------
    def today(self) -> date: ...
    def get_order(self, order_number: str) -> Order | None: ...
    def get_customer(self, customer_id: str) -> Customer | None: ...
    def get_product(self, product_id: str) -> Product | None: ...
    def get_variant(self, variant_id: str) -> tuple[Product, Variant] | None: ...
    def policy_text(self) -> str: ...

    # --- customer-safe writes ------------------------------------------------------------------
    def create_return(self, order_number: str, items: list[tuple[str, int]], reason: str) -> Return: ...
    def create_exchange(
        self, order_number: str, line_item_id: str, new_variant_id: str, reason: str
    ) -> Exchange: ...

    # --- privileged (owner-approved only) ------------------------------------------------------
    def refund(self, order_number: str, amount: float, reason: str) -> Refund: ...
    def cancel_order(self, order_number: str, reason: str) -> Order: ...

    # --- test / benchmark support --------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]: ...
    def reset(self) -> None: ...
