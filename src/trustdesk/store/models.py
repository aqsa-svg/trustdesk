"""Store data models, modelled on Shopify's order / product / return concepts."""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, Field


class Variant(BaseModel):
    variant_id: str
    sku: str
    title: str
    size: str
    color: str
    price: float
    inventory_quantity: int


class Product(BaseModel):
    product_id: str
    title: str
    product_type: str
    final_sale: bool = False
    variants: list[Variant]


class Customer(BaseModel):
    customer_id: str
    first_name: str
    last_name: str
    email: str


class LineItem(BaseModel):
    line_item_id: str
    product_id: str
    variant_id: str
    title: str
    variant_title: str
    quantity: int
    price: float
    returned_quantity: int = 0
    exchanged_quantity: int = 0

    @property
    def open_quantity(self) -> int:
        """Units still with the customer that could be returned or exchanged."""
        return self.quantity - self.returned_quantity - self.exchanged_quantity


class ReturnItem(BaseModel):
    line_item_id: str
    quantity: int


class Return(BaseModel):
    return_id: str
    status: str  # requested | completed
    items: list[ReturnItem]
    reason: str
    created_at: str


class Exchange(BaseModel):
    exchange_id: str
    line_item_id: str
    from_variant_id: str
    to_variant_id: str
    reason: str
    created_at: str


class Refund(BaseModel):
    refund_id: str
    amount: float
    reason: str


class Order(BaseModel):
    order_number: str
    customer_id: str
    email: str
    created_at: str
    financial_status: str  # paid | partially_refunded | refunded
    fulfillment_status: str  # unfulfilled | fulfilled
    delivery_status: str  # none | in_transit | delivered
    fulfilled_at: str | None = None
    delivered_at: str | None = None
    tracking_number: str | None = None
    carrier: str | None = None
    cancelled_at: str | None = None
    cancel_reason: str | None = None
    subtotal: float
    shipping: float
    total: float
    refunded_amount: float = 0.0
    note: str | None = None
    line_items: list[LineItem]
    returns: list[Return] = Field(default_factory=list)
    exchanges: list[Exchange] = Field(default_factory=list)
    refunds: list[Refund] = Field(default_factory=list)

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled_at is not None

    @property
    def refundable_amount(self) -> float:
        return round(self.total - self.refunded_amount, 2)

    def days_since_delivery(self, today: date) -> int | None:
        if not self.delivered_at:
            return None
        return (today - date.fromisoformat(self.delivered_at)).days

    def line_item(self, line_item_id: str) -> LineItem | None:
        return next((li for li in self.line_items if li.line_item_id == line_item_id), None)
