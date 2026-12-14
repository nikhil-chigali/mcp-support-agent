"""The store's responses, as the MCP server reads them.

Written by hand against `docs/openapi.json`. Each model mirrors the spec schema of the same
name (or `spec_name`), and `test_store_contract.py` checks every field against it. Fields we
don't read are ignored, so a field the store adds is harmless. Every field we do read is
required, so a renamed or missing one fails loudly as a `StoreError` instead of reaching the
model as `None`.

Enums are copied from the spec; the contract test checks the values still match.
"""

from datetime import date, datetime
from enum import StrEnum
from typing import ClassVar

from pydantic import BaseModel, ConfigDict


class StoreModel(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    spec_name: ClassVar[str] = ""
    """The spec schema this model mirrors, when it isn't the class name."""

    @classmethod
    def spec_schema(cls) -> str:
        return cls.spec_name or cls.__name__


class Reason(StrEnum):
    DAMAGED = "damaged"
    DEFECTIVE = "defective"
    CHANGED_MIND = "changed_mind"
    NOT_DELIVERED = "not_delivered"


class OrderStatus(StrEnum):
    PLACED = "placed"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    LOST = "lost"
    CANCELLED = "cancelled"


class Remedy(StrEnum):
    REFUND = "refund"
    REPLACEMENT = "replacement"
    CANCEL = "cancel"


class RefundMethod(StrEnum):
    ORIGINAL_PAYMENT = "original_payment"
    STORE_CREDIT = "store_credit"


class TicketStatus(StrEnum):
    OPEN = "open"
    WAITING = "waiting"
    RESOLVED = "resolved"
    ESCALATED = "escalated"


class ReturnStatus(StrEnum):
    AWAITING = "awaiting"
    RECEIVED = "received"


class ReplacementStatus(StrEnum):
    CREATED = "created"
    SHIPPED = "shipped"


class Customer(StoreModel):
    id: int
    name: str
    email: str
    created_at: datetime


class CustomerList(StoreModel):
    customers: list[Customer]


class ItemSummary(StoreModel):
    order_item_id: int
    sku: str
    name: str
    qty: int


class OrderSummary(StoreModel):
    id: int
    customer_id: int
    status: OrderStatus
    placed_at: datetime
    shipped_at: datetime | None
    delivered_at: datetime | None
    expected_by: date
    cancelled_at: datetime | None
    total_cents: int
    refunded_cents: int
    items: list[ItemSummary]


class OrderList(StoreModel):
    orders: list[OrderSummary]


class OrderItem(StoreModel):
    id: int
    sku: str
    name: str
    qty: int
    unit_price_cents: int
    paid_cents: int
    refunded_cents: int
    remaining_cents: int


class RefundRecord(StoreModel):
    id: int
    order_id: int
    order_item_id: int
    amount_cents: int
    method: RefundMethod
    reason: str
    rule: str
    approved_by: str | None
    created_at: datetime


class ReturnRecord(StoreModel):
    id: int
    order_item_id: int
    refund_id: int | None
    replacement_id: int | None
    status: ReturnStatus
    created_at: datetime


class ReplacementRecord(StoreModel):
    id: int
    order_item_id: int
    status: ReplacementStatus
    created_at: datetime


class OrderDetail(StoreModel):
    """One order with its lines and everything done to it so far."""

    id: int
    customer_id: int
    status: OrderStatus
    placed_at: datetime
    shipped_at: datetime | None
    delivered_at: datetime | None
    expected_by: date
    cancelled_at: datetime | None
    total_cents: int
    refunded_cents: int
    items: list[OrderItem]
    refunds: list[RefundRecord]
    returns: list[ReturnRecord]
    replacements: list[ReplacementRecord]


class TicketSummary(StoreModel):
    id: int
    customer_email: str
    subject: str
    status: TicketStatus
    created_at: datetime


class CustomerHistory(StoreModel):
    customer: Customer
    orders: list[OrderSummary]
    refunds: list[RefundRecord]
    tickets: list[TicketSummary]


class Eligibility(StoreModel):
    """The store's verdict for one order line, judged as of `as_of`."""

    spec_name: ClassVar[str] = "EligibilityOut"

    order_item_id: int
    reason: Reason
    as_of: date
    eligible: bool
    rule: str | None
    remedies: list[Remedy]
    method: RefundMethod | None
    paid_cents: int
    already_refunded_cents: int
    restocking_fee_cents: int
    max_refund_cents: int
    return_required: bool
    requires_manager_approval: bool
    explanation: str


class PolicyText(StoreModel):
    markdown: str
