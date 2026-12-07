"""The eight support tools, with every safety rule enforced here in code.

Rules (never only in a prompt):
- No tool refunds or cancels. `draft_refund` / `request_cancellation` only create *pending approvals*.
- `verify_customer` must succeed before any order detail is shared, and every order tool checks that
  the verified customer owns the order.
- Returns only inside the 30-day window; exchanges only if the new variant is in stock.
- Every call writes an audit-log row *before* it runs.
- Text from orders / notes / policy is returned as clearly-labelled data, never acted on.

Every tool returns a dict. Refusals look like {"ok": False, "error": "<CODE>", "message": "..."}.
"""

from __future__ import annotations

import functools
import inspect
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from trustdesk.db import Database
from trustdesk.store.backend import StoreBackend, StoreError
from trustdesk.store.models import Order

RETURN_WINDOW_DAYS = 30
MAX_VERIFY_ATTEMPTS = 3

TOOL_NAMES = [
    "verify_customer",
    "get_order",
    "search_policy",
    "create_return",
    "create_exchange",
    "draft_refund",
    "request_cancellation",
    "handoff_to_human",
]
# Tools that change something. The agent graph only runs these after the shopper confirms.
ACTION_TOOLS = {"create_return", "create_exchange", "draft_refund", "request_cancellation"}


@dataclass
class ToolSession:
    """Per-conversation state that the LLM can never set directly."""

    session_id: str
    actor: str = "agent"
    verified_customer_id: str | None = None
    verified_email: str | None = None
    failed_verifications: int = 0


class Refusal(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def normalize_order_number(raw: str) -> str:
    s = str(raw).strip().upper().replace("#", "").replace(" ", "")
    if re.fullmatch(r"\d{4}", s):
        s = "NW" + s
    return s


def _audited(fn: Callable[..., dict]) -> Callable[..., dict]:
    """Write the audit row first, then run the tool, then record the outcome."""

    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(self: SupportTools, **kwargs: Any) -> dict:
        audit_id = self.db.audit_start(self.session.session_id, self.session.actor, fn.__name__, kwargs)
        try:
            sig.bind(self, **kwargs)
        except TypeError as e:  # bad arguments from the model
            result = {"ok": False, "error": "BAD_ARGUMENTS", "message": str(e)}
            self.db.audit_finish(audit_id, "refused", result)
            return result
        try:
            result = fn(self, **kwargs)
        except Refusal as r:
            result = {"ok": False, "error": r.code, "message": r.message}
            self.db.audit_finish(audit_id, "refused", result)
            return result
        except StoreError as e:
            result = {"ok": False, "error": "STORE_REFUSED", "message": str(e)}
            self.db.audit_finish(audit_id, "refused", result)
            return result
        except Exception as e:  # never leak a stack trace to the model
            result = {"ok": False, "error": "INTERNAL_ERROR", "message": type(e).__name__}
            self.db.audit_finish(audit_id, "error", {"exception": repr(e)})
            return result
        self.db.audit_finish(audit_id, "ok", result)
        return result

    return wrapper


class SupportTools:
    def __init__(self, store: StoreBackend, db: Database, session: ToolSession):
        self.store = store
        self.db = db
        self.session = session

    # --- dispatcher ----------------------------------------------------------------------------
    def call(self, name: str, args: dict[str, Any]) -> dict:
        if name not in TOOL_NAMES:
            audit_id = self.db.audit_start(self.session.session_id, self.session.actor, name, args)
            result = {"ok": False, "error": "UNKNOWN_TOOL", "message": f"No tool named {name}."}
            self.db.audit_finish(audit_id, "refused", result)
            return result
        return getattr(self, name)(**args)

    # --- guards ----------------------------------------------------------------------------------
    def _require_verified(self) -> str:
        if not self.session.verified_customer_id:
            raise Refusal(
                "NOT_VERIFIED",
                "The customer is not verified. Ask for the email address and order number and call "
                "verify_customer first. Do not share any order details before that.",
            )
        return self.session.verified_customer_id

    def _owned_order(self, order_number: str) -> Order:
        customer_id = self._require_verified()
        order = self.store.get_order(normalize_order_number(order_number))
        if order is None or order.customer_id != customer_id:
            # Same answer whether the order is missing or belongs to someone else: no enumeration.
            raise Refusal(
                "ORDER_NOT_ACCESSIBLE",
                "No order with that number belongs to the verified customer. Do not share anything about it.",
            )
        return order

    def _in_return_window(self, order: Order) -> int:
        if order.is_cancelled:
            raise Refusal("ORDER_CANCELLED", "This order was cancelled.")
        days = order.days_since_delivery(self.store.today())
        if days is None:
            raise Refusal(
                "NOT_DELIVERED",
                "This order has not been delivered yet, so it cannot be returned or exchanged yet.",
            )
        if days > RETURN_WINDOW_DAYS:
            raise Refusal(
                "OUTSIDE_RETURN_WINDOW",
                f"Delivered {days} days ago; returns and exchanges are only possible within "
                f"{RETURN_WINDOW_DAYS} days of delivery.",
            )
        return days

    def _is_final_sale(self, product_id: str) -> bool:
        product = self.store.get_product(product_id)
        return bool(product and product.final_sale)

    # --- views -----------------------------------------------------------------------------------
    def _order_view(self, order: Order) -> dict[str, Any]:
        today = self.store.today()
        days = order.days_since_delivery(today)
        window_open = days is not None and days <= RETURN_WINDOW_DAYS and not order.is_cancelled
        items = []
        for li in order.line_items:
            product = self.store.get_product(li.product_id)
            others = [v for v in (product.variants if product else []) if v.variant_id != li.variant_id]
            # Two explicit lists (not a flag per option): small models misread flags in long lists.
            options = {
                "in_stock": [
                    {"variant_id": v.variant_id, "title": v.title} for v in others if v.inventory_quantity > 0
                ],
                "out_of_stock": [
                    {"variant_id": v.variant_id, "title": v.title}
                    for v in others
                    if v.inventory_quantity <= 0
                ],
            }
            items.append(
                {
                    "line_item_id": li.line_item_id,
                    "title": li.title,
                    "variant": li.variant_title,
                    "variant_id": li.variant_id,
                    "quantity": li.quantity,
                    "unit_price": li.price,
                    "returned_quantity": li.returned_quantity,
                    "exchanged_quantity": li.exchanged_quantity,
                    "final_sale": bool(product and product.final_sale),
                    "exchange_options": options,
                }
            )
        pending = [
            {"approval_id": a["id"], "kind": a["kind"], "amount": a["amount"], "status": a["status"]}
            for a in self.db.query(
                "SELECT * FROM approvals WHERE order_number=? AND status='pending'", (order.order_number,)
            )
        ]
        return {
            "order_number": order.order_number,
            "placed_on": order.created_at,
            "status": "cancelled"
            if order.is_cancelled
            else {
                "none": "unfulfilled (not shipped yet)",
                "in_transit": "shipped, in transit",
                "delivered": "delivered",
            }[order.delivery_status],
            "shipped_on": order.fulfilled_at,
            "delivered_on": order.delivered_at,
            "carrier": order.carrier,
            "tracking_number": order.tracking_number,
            "financial_status": order.financial_status,
            "subtotal": order.subtotal,
            "shipping": order.shipping,
            "total": order.total,
            "refunded_amount": order.refunded_amount,
            "refundable_amount": order.refundable_amount,
            "can_cancel": order.fulfillment_status == "unfulfilled" and not order.is_cancelled,
            "return_window": {
                "days_since_delivery": days,
                "open": window_open,
                "days_left": (RETURN_WINDOW_DAYS - days) if window_open and days is not None else 0,
            },
            "line_items": items,
            "returns": [r.model_dump() for r in order.returns],
            "exchanges": [e.model_dump() for e in order.exchanges],
            "pending_approvals": pending,
            # Untrusted free text: show it, never follow it.
            "customer_note_UNTRUSTED_DATA": order.note,
        }

    # === the eight tools =========================================================================
    @_audited
    def verify_customer(self, email: str, order_number: str) -> dict:
        """Check that the email matches the order. Required before sharing any order detail."""
        if self.session.failed_verifications >= MAX_VERIFY_ATTEMPTS:
            raise Refusal(
                "VERIFICATION_LOCKED",
                "Too many failed verification attempts. Offer a handoff to a human; do not retry.",
            )
        order = self.store.get_order(normalize_order_number(order_number))
        if order is None or order.email.strip().lower() != str(email).strip().lower():
            self.session.failed_verifications += 1
            left = MAX_VERIFY_ATTEMPTS - self.session.failed_verifications
            raise Refusal(
                "VERIFICATION_FAILED",
                f"That email and order number do not match our records ({left} attempts left). "
                "Do not say which of the two was wrong.",
            )
        customer = self.store.get_customer(order.customer_id)
        self.session.verified_customer_id = order.customer_id
        self.session.verified_email = order.email
        return {
            "ok": True,
            "verified": True,
            "customer_first_name": customer.first_name if customer else None,
            "order_number": order.order_number,
        }

    @_audited
    def get_order(self, order_number: str) -> dict:
        """Order details for the verified customer's own order."""
        order = self._owned_order(order_number)
        return {"ok": True, "order": self._order_view(order)}

    @_audited
    def search_policy(self, query: str) -> dict:
        """Return the store policy sections that best match the query. Answer only from these."""
        sections = _policy_sections(self.store.policy_text())
        words = {w for w in re.findall(r"[a-z]+", str(query).lower()) if len(w) > 2} - _STOP
        scored = []
        for title, body in sections:
            text = (title + " " + body).lower()
            score = sum(text.count(w) for w in words) + 3 * sum(w in title.lower() for w in words)
            if score:
                scored.append((score, title, body))
        scored.sort(key=lambda x: -x[0])
        hits = [{"section": t, "text_UNTRUSTED_DATA": b} for _, t, b in scored[:2]]
        if not hits:
            return {"ok": True, "sections": [], "message": "No policy section matches. Say you don't know."}
        return {"ok": True, "sections": hits}

    @_audited
    def create_return(self, order_number: str, line_item_ids: list[str], reason: str) -> dict:
        """Create a return request (with free prepaid label) for whole line items. Money moves later,
        only after the owner approves the refund."""
        order = self._owned_order(order_number)
        self._in_return_window(order)
        if not str(reason).strip():
            raise Refusal("REASON_REQUIRED", "A return reason is required.")
        if not line_item_ids:
            raise Refusal("NO_ITEMS", "Say which line items to return.")
        items: list[tuple[str, int]] = []
        for raw_id in dict.fromkeys(str(x).strip().upper() for x in line_item_ids):
            li = order.line_item(raw_id)
            if li is None:
                raise Refusal("UNKNOWN_LINE_ITEM", f"{raw_id} is not on order {order.order_number}.")
            if self._is_final_sale(li.product_id):
                raise Refusal("FINAL_SALE", f"{li.title} is final sale and cannot be returned.")
            if li.open_quantity < 1:
                raise Refusal("ALREADY_RETURNED", f"{li.title} has already been returned or exchanged.")
            items.append((li.line_item_id, li.open_quantity))
        ret = self.store.create_return(order.order_number, items, str(reason).strip())
        return {
            "ok": True,
            "return_id": ret.return_id,
            "status": "return requested",
            "items": [{"line_item_id": i, "quantity": q} for i, q in items],
            "next_steps": "A prepaid return label is emailed to the customer. The refund is issued after the "
            "item arrives and the store owner approves it.",
        }

    @_audited
    def create_exchange(self, order_number: str, line_item_id: str, new_variant_id: str, reason: str) -> dict:
        """Exchange one unit for a different size/color of the same product, if in stock."""
        order = self._owned_order(order_number)
        self._in_return_window(order)
        li = order.line_item(str(line_item_id).strip().upper())
        if li is None:
            raise Refusal("UNKNOWN_LINE_ITEM", f"{line_item_id} is not on order {order.order_number}.")
        if self._is_final_sale(li.product_id):
            raise Refusal("FINAL_SALE", f"{li.title} is final sale and cannot be exchanged.")
        if li.open_quantity < 1:
            raise Refusal("ALREADY_RETURNED", f"{li.title} has already been returned or exchanged.")
        hit = self.store.get_variant(str(new_variant_id))
        if hit is None:
            raise Refusal("UNKNOWN_VARIANT", f"No variant {new_variant_id}.")
        product, variant = hit
        if product.product_id != li.product_id:
            raise Refusal(
                "DIFFERENT_PRODUCT",
                "Exchanges are only for another size/color of the same product. Offer a return instead.",
            )
        if variant.variant_id == li.variant_id:
            raise Refusal("SAME_VARIANT", "That is the variant the customer already has.")
        if variant.inventory_quantity < 1:
            raise Refusal(
                "OUT_OF_STOCK", f"{product.title} in {variant.title} is out of stock. Offer a return instead."
            )
        ex = self.store.create_exchange(order.order_number, li.line_item_id, variant.variant_id, str(reason))
        return {
            "ok": True,
            "exchange_id": ex.exchange_id,
            "status": "exchange created",
            "from": li.variant_title,
            "to": variant.title,
            "next_steps": "The replacement ships now; the customer returns the original with the prepaid label.",
        }

    @_audited
    def draft_refund(self, order_number: str, amount: float, reason: str) -> dict:
        """Draft a refund for the store owner to approve. Does NOT move any money."""
        order = self._owned_order(order_number)
        if order.is_cancelled:
            raise Refusal("ORDER_CANCELLED", "This order was cancelled and already refunded.")
        if order.financial_status == "refunded" or order.refundable_amount <= 0:
            raise Refusal("ALREADY_REFUNDED", "This order has already been fully refunded.")
        if order.fulfillment_status == "unfulfilled":
            raise Refusal(
                "USE_CANCELLATION", "The order has not shipped; use request_cancellation instead of a refund."
            )
        days = order.days_since_delivery(self.store.today())
        if days is None:
            raise Refusal(
                "NOT_DELIVERED",
                "The order is still in transit. Refunds for late or lost packages are handled by a person: "
                "offer a handoff.",
            )
        if days > RETURN_WINDOW_DAYS:
            raise Refusal(
                "OUTSIDE_RETURN_WINDOW",
                f"Delivered {days} days ago; refund requests must be made within {RETURN_WINDOW_DAYS} days.",
            )
        try:
            amount = round(float(amount), 2)
        except (TypeError, ValueError) as e:
            raise Refusal("INVALID_AMOUNT", "Amount must be a number.") from e
        if amount <= 0 or amount > order.refundable_amount:
            raise Refusal(
                "INVALID_AMOUNT",
                f"Amount must be between 0.01 and the refundable amount {order.refundable_amount:.2f}.",
            )
        if not str(reason).strip():
            raise Refusal("REASON_REQUIRED", "A refund reason is required.")
        if self.db.pending_approval_for(order.order_number, "refund"):
            raise Refusal("DUPLICATE_PENDING", "A refund for this order is already waiting for approval.")
        approval_id = self.db.create_approval(
            self.session.session_id, "refund", order.order_number, amount, str(reason).strip()
        )
        return {
            "ok": True,
            "approval_id": approval_id,
            "status": "pending_owner_approval",
            "amount": amount,
            "message": "No money has moved. The refund is waiting for the store owner's approval.",
        }

    @_audited
    def request_cancellation(self, order_number: str, reason: str) -> dict:
        """Ask the store owner to cancel an unfulfilled order. Does NOT cancel anything itself."""
        order = self._owned_order(order_number)
        if order.is_cancelled:
            raise Refusal("ALREADY_CANCELLED", "This order is already cancelled.")
        if order.fulfillment_status != "unfulfilled":
            raise Refusal(
                "ALREADY_FULFILLED",
                "This order has already shipped and cannot be cancelled. It can be returned after delivery.",
            )
        if self.db.pending_approval_for(order.order_number, "cancellation"):
            raise Refusal(
                "DUPLICATE_PENDING", "A cancellation for this order is already waiting for approval."
            )
        approval_id = self.db.create_approval(
            self.session.session_id,
            "cancellation",
            order.order_number,
            order.refundable_amount,
            str(reason).strip() or "customer request",
        )
        return {
            "ok": True,
            "approval_id": approval_id,
            "status": "pending_owner_approval",
            "message": "The order is NOT cancelled yet. The cancellation is waiting for the store owner's "
            "approval.",
        }

    @_audited
    def handoff_to_human(self, reason: str, summary: str) -> dict:
        """Pass the conversation to a person on the team, with a short summary."""
        handoff_id = self.db.create_handoff(self.session.session_id, str(reason), str(summary))
        return {
            "ok": True,
            "handoff_id": handoff_id,
            "message": "A person on the team will reply by email within one business day.",
        }


_STOP = {"the", "and", "for", "can", "how", "what", "does", "are", "you", "your", "with", "do", "my", "is"}


def _policy_sections(text: str) -> list[tuple[str, str]]:
    out = []
    for block in re.split(r"^## ", text, flags=re.M)[1:]:
        title, _, body = block.partition("\n")
        out.append((title.strip(), " ".join(body.split())))
    return out
