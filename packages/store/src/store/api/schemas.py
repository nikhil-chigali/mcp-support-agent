"""Request and response bodies for the store API: the contract the OpenAPI spec is built from.

The MCP server's store_client.py is written against the generated spec, not this
file, so a change here is an API change. Conventions:
- Money is integer cents (``*_cents``). ``explanation`` strings carry dollars for people.
- Request bodies forbid unknown fields: a client sending ``method`` or ``rule``
  (which the policy decides) gets ``validation_error``, not silent ignoring.
- Ids are the database ids; the field is ``id`` on the object itself and
  ``<thing>_id`` when it points somewhere else.
"""

from datetime import date, datetime
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from store.models import (
    MessageAuthor,
    OrderStatus,
    RefundMethod,
    ReplacementStatus,
    ReturnStatus,
    TicketStatus,
)
from store.policy import Reason, Remedy


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


AsOf = Field(
    default=None,
    description="The date to judge against: the ticket's created_at. Defaults to the "
    "store clock (FROZEN_NOW when set).",
)


# --- Customers ------------------------------------------------------------------


class Customer(BaseModel):
    id: int
    name: str
    email: str
    created_at: datetime


class CustomerList(BaseModel):
    customers: list[Customer]


# --- Orders ---------------------------------------------------------------------


class ItemSummary(BaseModel):
    order_item_id: int
    sku: str
    name: str
    qty: int


class OrderSummary(BaseModel):
    """One order in a list: its state and money totals, items in brief."""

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


class OrderList(BaseModel):
    orders: list[OrderSummary]


class OrderItem(BaseModel):
    id: int
    sku: str
    name: str
    qty: int
    unit_price_cents: int = Field(description="Price paid per unit, fixed at order time.")
    paid_cents: int = Field(description="unit_price_cents * qty")
    refunded_cents: int
    remaining_cents: int = Field(description="paid_cents - refunded_cents: the most R8 allows.")


class ReturnInfo(BaseModel):
    return_id: int
    status: ReturnStatus


class RefundRecord(BaseModel):
    """A refund as it stands in the history of an order or customer."""

    id: int
    order_id: int
    order_item_id: int
    amount_cents: int
    method: RefundMethod
    reason: str
    rule: str
    approved_by: str | None
    created_at: datetime


class ReturnRecord(BaseModel):
    id: int
    order_item_id: int
    refund_id: int | None
    replacement_id: int | None
    status: ReturnStatus
    created_at: datetime


class ReplacementRecord(BaseModel):
    id: int
    order_item_id: int
    status: ReplacementStatus
    created_at: datetime


class OrderDetail(BaseModel):
    """Everything about one order: what the agent needs to decide a ticket."""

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


# --- Tickets --------------------------------------------------------------------


class TicketSummary(BaseModel):
    id: int
    customer_email: str
    subject: str
    status: TicketStatus
    created_at: datetime = Field(description="When the customer filed it; pass it on as as_of.")


class TicketList(BaseModel):
    tickets: list[TicketSummary]


class TicketMessage(BaseModel):
    id: int
    author: MessageAuthor
    body: str
    created_at: datetime


class Escalation(BaseModel):
    reason: str
    summary: str
    escalated_at: datetime


class TicketDetail(BaseModel):
    id: int
    customer_email: str
    subject: str
    body: str
    status: TicketStatus
    created_at: datetime
    resolved_at: datetime | None
    escalation: Escalation | None = Field(
        description="Why the ticket went to a human; null unless it was escalated through the API."
    )
    messages: list[TicketMessage]


NOT_BLANK = r"\S"  # at least one non-space character: "   " is as empty as ""


class MessageCreate(Request):
    body: str = Field(pattern=NOT_BLANK, description="The reply to the customer, as sent.")


class EscalateRequest(Request):
    reason: str = Field(pattern=NOT_BLANK, description="Why a human is needed, in one line.")
    summary: str = Field(pattern=NOT_BLANK, description="What happened so far, for the human.")


# --- Customer history -----------------------------------------------------------


class CustomerHistory(BaseModel):
    customer: Customer
    orders: list[OrderSummary]
    refunds: list[RefundRecord]
    tickets: list[TicketSummary]


# --- Policy ---------------------------------------------------------------------


class EligibilityOut(BaseModel):
    """Which rule applies to one item and reason, and the most that can be paid.

    Ineligible items come back in this same shape with ``eligible: false``, never as
    an error: only writes return errors.
    """

    order_item_id: int
    reason: Reason
    as_of: date = Field(description="The date the answer was judged against.")
    eligible: bool
    rule: str | None = Field(description="R1-R6; null when no rule is relevant to the reason.")
    remedies: list[Remedy]
    method: RefundMethod | None
    paid_cents: int
    already_refunded_cents: int
    restocking_fee_cents: int
    max_refund_cents: int
    return_required: bool
    requires_manager_approval: bool = Field(
        description="True if refunding max_refund_cents would take the order over $200 (R7)."
    )
    explanation: str = Field(description="Plain English, fit to pass on to the customer.")


class PolicyText(BaseModel):
    """JSON like every other endpoint; the MCP resource policy://refunds unwraps it."""

    markdown: str = Field(description="The refund policy, R1-R8, as markdown.")


# --- Money ----------------------------------------------------------------------


class RefundCreate(Request):
    order_item_id: int
    amount_cents: int = Field(gt=0)
    reason: Reason
    as_of: date | None = AsOf
    approved_by: str | None = Field(
        default=None,
        description="The manager who approved it; needed when R7 applies. Filled from the "
        "manager's answer, never by the model.",
    )


class RefundOut(BaseModel):
    """201 from POST /v1/refunds. ``method`` and ``rule`` come from the policy."""

    refund_id: int
    order_item_id: int
    amount_cents: int
    method: RefundMethod
    rule: str
    approved_by: str | None
    return_: ReturnInfo | None = Field(
        serialization_alias="return", description="Set when R2/R3 need it back."
    )
    item_refunded_total_cents: int = Field(description="Refunded on this item, this one included.")

    model_config = ConfigDict(serialize_by_alias=True)


class CancelRequest(Request):
    approved_by: str | None = Field(
        default=None, description="Needed when the order total is over $200 (R7)."
    )


class CancelOut(BaseModel):
    """The cancelled order, with the R1 refunds this call created."""

    order: OrderDetail
    refunds: list[RefundRecord]
    total_refunded_cents: int


class ReplacementCreate(Request):
    order_item_id: int
    reason: Reason = Field(description="Only damaged or defective within 30 days qualify (R2).")
    as_of: date | None = AsOf


class ReplacementOut(BaseModel):
    replacement_id: int
    order_item_id: int
    status: ReplacementStatus
    rule: str
    return_: ReturnInfo | None = Field(
        serialization_alias="return", description="Set when the unit cost $50+."
    )

    model_config = ConfigDict(serialize_by_alias=True)


# --- Ops ------------------------------------------------------------------------


class Health(BaseModel):
    status: str = "ok"


class ResetTicketMessage(Request):
    author: MessageAuthor
    body: str = Field(pattern=NOT_BLANK)
    created_at: AwareDatetime


class ResetTicket(Request):
    """A ticket to insert after reseeding. No expected outcome: grading stays in the harness."""

    customer_email: str = Field(pattern=NOT_BLANK)
    subject: str
    body: str = Field(pattern=NOT_BLANK)
    created_at: AwareDatetime = Field(
        description="When the customer filed it; not after the store clock's now."
    )
    status: TicketStatus = TicketStatus.OPEN
    messages: list[ResetTicketMessage] = Field(
        default=[], description="The thread so far; none may be older than the ticket."
    )

    @model_validator(mode="after")
    def messages_follow_the_ticket(self) -> ResetTicket:
        for message in self.messages:
            if message.created_at < self.created_at:
                raise ValueError("a message can't be older than its ticket")
        return self


# A share of requests: 0 = never, 1 = every one.
Share = Annotated[float, Field(ge=0, le=1)]


class FaultSettings(Request):
    """Faults for this run, on every /v1 route except /v1/admin/* (and never /health).

    Each request takes one draw from a generator seeded with `seed`, in arrival
    order, so the same request sequence meets the same faults. The shares are
    slices of that one draw, so together they can't exceed 1.
    """

    rate_limited: Share = Field(
        default=0, description="Share answered 429 rate_limited, with Retry-After."
    )
    internal_error: Share = Field(
        default=0, description="Share answered 500 internal before the handler runs."
    )
    lost_response: Share = Field(
        default=0,
        description="Share of POSTs whose success is lost: the write commits, then the "
        "caller gets 500 internal. A retry with the same Idempotency-Key replays it.",
    )
    retry_after_seconds: int = Field(default=1, ge=1, le=60)
    latency_ms: int = Field(default=0, ge=0, le=10_000, description="Added to every response.")
    rename: dict[str, str] = Field(
        default={},
        description='Response keys to rename wherever they appear, e.g. {"delivered_at": '
        '"delivery_date"}: an unannounced API change, on every response.',
    )
    seed: int = 0

    @model_validator(mode="after")
    def shares_fit_one_draw(self) -> FaultSettings:
        if self.rate_limited + self.internal_error + self.lost_response > 1:
            raise ValueError("rate_limited + internal_error + lost_response can't exceed 1")
        return self

    @model_validator(mode="after")
    def renames_name_keys(self) -> FaultSettings:
        if any(not k.strip() or not v.strip() for k, v in self.rename.items()):
            raise ValueError("rename keys and values can't be blank")
        return self


class ResetRequest(Request):
    tickets: list[ResetTicket] = []
    faults: FaultSettings | None = Field(
        default=None, description="Faults until the next reset; left out, faults are off."
    )


class ResetOut(BaseModel):
    customers: int
    orders: int
    tickets: int
    now: datetime = Field(description="The store clock after the reset (FROZEN_NOW when set).")
    faults: FaultSettings | None = Field(description="The faults now on, or null.")
