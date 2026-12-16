"""The store's requests and responses, as the MCP server sends and reads them.

Written by hand against `docs/openapi.json`. Each model mirrors the spec schema of the same
name (or `spec_name`), and `test_store_contract.py` checks every field against it.

- Responses (`StoreModel`): fields we don't read are ignored, so a field the store adds is
  harmless. Every field we do read is required, so a renamed or missing one fails loudly as a
  `StoreError` instead of reaching the model as `None`.
- Requests (`StoreRequest`): every field the spec's schema has, no more (the store refuses
  unknown fields), with the spec's required fields required here too.

Enums are copied from the spec; the contract test checks the values still match.
"""

from datetime import date, datetime
from enum import StrEnum
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field


class StoreModel(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    spec_name: ClassVar[str] = ""
    """The spec schema this model mirrors, when it isn't the class name."""

    @classmethod
    def spec_schema(cls) -> str:
        return cls.spec_name or cls.__name__


class StoreRequest(BaseModel):
    """A request body. Sent with `None` fields left out, so an unset optional isn't sent."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    spec_name: ClassVar[str] = ""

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


class MessageAuthor(StrEnum):
    CUSTOMER = "customer"
    AGENT = "agent"
    HUMAN = "human"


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


# ---- writes: what the client sends -------------------------------------------------------------
# `as_of` and `approved_by` are filled by the server in Phase 4, never by the model.


class RefundCreate(StoreRequest):
    order_item_id: int
    amount_cents: int = Field(gt=0)
    reason: Reason
    as_of: date | None = None
    approved_by: str | None = None


class CancelRequest(StoreRequest):
    approved_by: str | None = None


class ReplacementCreate(StoreRequest):
    order_item_id: int
    reason: Reason
    as_of: date | None = None


class MessageCreate(StoreRequest):
    body: str = Field(pattern=r"\S")


class EscalateRequest(StoreRequest):
    reason: str = Field(pattern=r"\S")
    summary: str = Field(pattern=r"\S")


# ---- writes: what the store answers -----------------------------------------------------------


class ReturnInfo(StoreModel):
    return_id: int
    status: ReturnStatus


class RefundOut(StoreModel):
    refund_id: int
    order_item_id: int
    amount_cents: int
    method: RefundMethod
    rule: str
    approved_by: str | None
    return_: ReturnInfo | None = Field(alias="return")  # `return` is a Python keyword
    item_refunded_total_cents: int


class CancelOut(StoreModel):
    order: OrderDetail
    refunds: list[RefundRecord]
    total_refunded_cents: int


class ReplacementOut(StoreModel):
    replacement_id: int
    order_item_id: int
    status: ReplacementStatus
    rule: str
    return_: ReturnInfo | None = Field(alias="return")


class TicketMessage(StoreModel):
    id: int
    author: MessageAuthor
    body: str
    created_at: datetime


class Escalation(StoreModel):
    reason: str
    summary: str
    escalated_at: datetime


class TicketDetail(StoreModel):
    id: int
    customer_email: str
    subject: str
    body: str
    status: TicketStatus
    created_at: datetime
    resolved_at: datetime | None
    escalation: Escalation | None
    messages: list[TicketMessage]
