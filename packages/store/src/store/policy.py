"""The refund policy, R1-R9, as pure functions.

No database, no clock, no HTTP. The API layer reads the facts (with the order row
locked, for R7) and passes them in with `as_of`, the date the ticket was filed.
Everything here is then testable with plain values, and the money logic lives
in exactly one place.

Rules (Store design):
  R1  Not shipped yet: cancel, full refund of every item.
  R2  Damaged or defective, days 0-30: full refund or replacement; return if the
      unit price is $50 or more.
  R3  Change of mind, days 0-30: refund minus a 10% fee, rounded down; return needed.
  R4  Never arrived: `lost` at once, or `shipped` from expected_by + 10 days. Full refund.
  R5  Defective, days 31-90: store credit, no return.
  R6  Anything else: deny, with the reason.
  R7  Approval needed when the order's total refunded, including this refund,
      goes over $200 (per order, running total).
  R8  Never refund more than what is left on the line.
  R9  One remedy per item: a replaced line gets no refund and no second replacement,
      and a line with any refund can't be replaced.

Days are calendar days in UTC; the delivery day is day 0.
"""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Any

from store.models import OrderStatus, RefundMethod

REFUND_WINDOW_DAYS = 30  # R2, R3
STORE_CREDIT_WINDOW_DAYS = 90  # R5
NOT_DELIVERED_GRACE_DAYS = 10  # R4
RETURN_THRESHOLD_CENTS = 5000  # R2: unit price of $50 or more must come back
APPROVAL_THRESHOLD_CENTS = 20000  # R7
RESTOCKING_FEE_PERCENT = 10  # R3, rounded down


class Reason(StrEnum):
    DAMAGED = "damaged"
    DEFECTIVE = "defective"
    CHANGED_MIND = "changed_mind"
    NOT_DELIVERED = "not_delivered"


class Remedy(StrEnum):
    REFUND = "refund"
    REPLACEMENT = "replacement"
    CANCEL = "cancel"


class PolicyError(Exception):
    """A request the policy refuses. `code` is the API error code (Store design)."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


@dataclass(frozen=True)
class ItemFacts:
    """What the policy needs to know about one order line, read from the database."""

    order_status: OrderStatus
    delivered_at: datetime | None
    expected_by: date
    unit_price_cents: int
    qty: int
    refunded_cents: int = 0  # already refunded on this line (R8)
    order_refunded_cents: int = 0  # already refunded on the whole order (R7)
    replacement_id: int | None = None  # a replacement already sent for this line (R9)

    @property
    def paid_cents(self) -> int:
        return self.unit_price_cents * self.qty

    @property
    def remaining_cents(self) -> int:
        return self.paid_cents - self.refunded_cents


@dataclass(frozen=True)
class Eligibility:
    """The answer to "what can this customer get for this item, for this reason?"."""

    eligible: bool
    rule: str | None
    explanation: str
    paid_cents: int
    already_refunded_cents: int
    remedies: tuple[Remedy, ...] = ()
    method: RefundMethod | None = None
    restocking_fee_cents: int = 0
    max_refund_cents: int = 0
    return_required: bool = False
    requires_manager_approval: bool = False


@dataclass(frozen=True)
class RefundPlan:
    """A refund the policy allows. `rule` and `method` come from here, never the caller."""

    rule: str
    method: RefundMethod
    amount_cents: int
    return_required: bool
    approved_by: str | None


@dataclass(frozen=True)
class ReplacementPlan:
    rule: str
    return_required: bool


@dataclass(frozen=True)
class CancelPlan:
    refunds: dict[int, int] = field(default_factory=dict)  # order_item_id -> cents
    total_cents: int = 0
    approved_by: str | None = None
    rule: str = "R1"


# --- Helpers ------------------------------------------------------------------


def utc_date(moment: datetime) -> date:
    return moment.astimezone(UTC).date()


def days_since(moment: datetime, as_of: date) -> int:
    """Calendar days in UTC from `moment` to `as_of`; the day of `moment` is day 0."""
    return (as_of - utc_date(moment)).days


def restocking_fee(amount_cents: int) -> int:
    """R3: the restocking fee, rounded down in the customer's favor."""
    return amount_cents * RESTOCKING_FEE_PERCENT // 100


def needs_approval(order_refunded_cents: int, amount_cents: int) -> bool:
    """R7: does this refund take the order's running total over $200?"""
    return order_refunded_cents + amount_cents > APPROVAL_THRESHOLD_CENTS


def usd(cents: int) -> str:
    return f"${cents // 100}.{cents % 100:02d}"


# --- Eligibility ----------------------------------------------------------------


def check_eligibility(facts: ItemFacts, reason: Reason, as_of: date) -> Eligibility:
    status = facts.order_status
    if status is OrderStatus.CANCELLED:
        return _deny(facts, None, "The order was cancelled; its items were refunded then.")
    if facts.replacement_id is not None:
        return _deny(
            facts,
            "R9",
            f"Already replaced (replacement {facts.replacement_id}): each item gets one "
            "remedy, so it can't be refunded or replaced again.",
        )
    if facts.remaining_cents == 0:
        return _deny(facts, "R8", f"Already refunded in full ({usd(facts.paid_cents)}).")
    if status is OrderStatus.PLACED:
        return _grant(
            facts,
            "R1",
            "Not shipped yet: cancel the order for a full refund of every item.",
            remedies=(Remedy.CANCEL,),
        )
    if reason is Reason.NOT_DELIVERED:
        return _not_delivered(facts, as_of)
    if status is not OrderStatus.DELIVERED:
        return _deny(
            facts,
            None,
            f"The order is {status}, not delivered, so it can't be refunded as {reason}.",
        )
    return _delivered(facts, reason, as_of)


def _delivered(facts: ItemFacts, reason: Reason, as_of: date) -> Eligibility:
    assert facts.delivered_at is not None  # the orders CHECK guarantees it
    day = days_since(facts.delivered_at, as_of)
    delivered_on = utc_date(facts.delivered_at)
    if day < 0:
        raise PolicyError(
            "validation_error",
            f"as_of {as_of} is before the delivery on {delivered_on}.",
            delivered_on=delivered_on.isoformat(),
            as_of=as_of.isoformat(),
        )
    when = f"Delivered {delivered_on}, reported {day} days later"

    if day <= REFUND_WINDOW_DAYS:
        if reason is Reason.CHANGED_MIND:
            return _grant(
                facts,
                "R3",
                f"{when}: change of mind within {REFUND_WINDOW_DAYS} days, "
                f"{RESTOCKING_FEE_PERCENT}% restocking fee, "
                "the item must be returned.",
                fee=True,
                return_required=True,
            )
        needs_return = facts.unit_price_cents >= RETURN_THRESHOLD_CENTS
        return_note = (
            f"the item must be returned ({usd(RETURN_THRESHOLD_CENTS)} or more)"
            if needs_return
            else f"no return needed (under {usd(RETURN_THRESHOLD_CENTS)})"
        )
        if facts.refunded_cents:  # R9: part refunded, so a replacement is off the table
            offer, remedies = "a refund of what is left, no replacement (R9)", (Remedy.REFUND,)
        else:
            offer, remedies = "full refund or a replacement", (Remedy.REFUND, Remedy.REPLACEMENT)
        return _grant(
            facts,
            "R2",
            f"{when}: {reason} within {REFUND_WINDOW_DAYS} days, {offer}; {return_note}.",
            remedies=remedies,
            return_required=needs_return,
        )

    if reason is Reason.DEFECTIVE and day <= STORE_CREDIT_WINDOW_DAYS:
        return _grant(
            facts,
            "R5",
            f"{when}: defective between {REFUND_WINDOW_DAYS + 1} and "
            f"{STORE_CREDIT_WINDOW_DAYS} days, store credit only.",
            method=RefundMethod.STORE_CREDIT,
        )
    return _deny(facts, "R6", f"{when}: past the window for {reason}.")


def _not_delivered(facts: ItemFacts, as_of: date) -> Eligibility:
    if facts.order_status is OrderStatus.LOST:
        return _grant(facts, "R4", "The carrier marked the order lost: full refund.")
    if facts.order_status is OrderStatus.SHIPPED:
        overdue = (as_of - facts.expected_by).days
        if overdue >= NOT_DELIVERED_GRACE_DAYS:
            return _grant(
                facts,
                "R4",
                f"Expected by {facts.expected_by}, still not delivered {overdue} days later: "
                "full refund.",
            )
        from_date = facts.expected_by + timedelta(days=NOT_DELIVERED_GRACE_DAYS)
        return _deny(
            facts,
            "R4",
            f"Expected by {facts.expected_by}; a refund for non-delivery applies from "
            f"{from_date}. Ask the customer to wait until then.",
        )
    assert facts.delivered_at is not None
    return _deny(
        facts,
        None,
        f"The order was delivered on {utc_date(facts.delivered_at)}, "
        "so it can't be refunded as not delivered.",
    )


def _grant(
    facts: ItemFacts,
    rule: str,
    explanation: str,
    *,
    remedies: tuple[Remedy, ...] = (Remedy.REFUND,),
    method: RefundMethod = RefundMethod.ORIGINAL_PAYMENT,
    fee: bool = False,
    return_required: bool = False,
) -> Eligibility:
    remaining = facts.remaining_cents
    fee_cents = restocking_fee(remaining) if fee else 0
    max_refund = remaining - fee_cents
    if facts.refunded_cents:
        explanation += (
            f" {usd(facts.refunded_cents)} of {usd(facts.paid_cents)} was already refunded."
        )
    return Eligibility(
        eligible=True,
        rule=rule,
        explanation=explanation,
        paid_cents=facts.paid_cents,
        already_refunded_cents=facts.refunded_cents,
        remedies=remedies,
        method=method,
        restocking_fee_cents=fee_cents,
        max_refund_cents=max_refund,
        return_required=return_required,
        requires_manager_approval=needs_approval(facts.order_refunded_cents, max_refund),
    )


def _deny(facts: ItemFacts, rule: str | None, explanation: str) -> Eligibility:
    return Eligibility(
        eligible=False,
        rule=rule,
        explanation=explanation,
        paid_cents=facts.paid_cents,
        already_refunded_cents=facts.refunded_cents,
    )


def _require(facts: ItemFacts, eligibility: Eligibility, remedy: Remedy) -> None:
    if not eligibility.eligible:
        # A literal choice, not a lookup: test_api_contract reads the codes from this source.
        rule = eligibility.rule
        code = (
            "already_refunded"
            if rule == "R8"
            else "already_replaced"
            if rule == "R9"
            else "not_eligible"
        )
        details: dict[str, Any] = {"rule": eligibility.rule}
        if eligibility.rule == "R9":
            details["replacement_id"] = facts.replacement_id
        raise PolicyError(code, eligibility.explanation, **details)
    if remedy is Remedy.REPLACEMENT and facts.refunded_cents and eligibility.rule == "R2":
        raise PolicyError(
            "remedy_not_allowed",
            f"{usd(facts.refunded_cents)} of this item was already refunded: each item gets "
            "one remedy (R9), so it can't also be replaced. Refund what is left instead.",
            rule="R9",
            remedies=list(eligibility.remedies),
        )
    if remedy not in eligibility.remedies:
        raise PolicyError(
            "remedy_not_allowed",
            f"{eligibility.rule} allows {', '.join(eligibility.remedies)}, not {remedy}.",
            rule=eligibility.rule,
            remedies=list(eligibility.remedies),
        )


# --- Writes ---------------------------------------------------------------------


def plan_refund(
    facts: ItemFacts,
    reason: Reason,
    as_of: date,
    amount_cents: int,
    approved_by: str | None = None,
) -> RefundPlan:
    """Check a proposed refund; the caller writes it only if this returns."""
    if amount_cents <= 0:
        raise ValueError("amount_cents must be positive; the API validates this first")
    eligibility = check_eligibility(facts, reason, as_of)
    _require(facts, eligibility, Remedy.REFUND)
    assert eligibility.rule is not None and eligibility.method is not None
    if amount_cents > eligibility.max_refund_cents:
        raise PolicyError(
            "amount_exceeds_max",
            f"{usd(amount_cents)} is more than the {usd(eligibility.max_refund_cents)} "
            f"{eligibility.rule} allows.",
            amount_cents=amount_cents,
            max_refund_cents=eligibility.max_refund_cents,
        )
    if needs_approval(facts.order_refunded_cents, amount_cents) and not approved_by:
        raise PolicyError(
            "approval_required",
            f"This refund takes the order's total refunded to "
            f"{usd(facts.order_refunded_cents + amount_cents)}, "
            f"over {usd(APPROVAL_THRESHOLD_CENTS)}: a manager must approve it.",
            order_refunded_cents=facts.order_refunded_cents,
            amount_cents=amount_cents,
            threshold_cents=APPROVAL_THRESHOLD_CENTS,
        )
    return RefundPlan(
        rule=eligibility.rule,
        method=eligibility.method,
        amount_cents=amount_cents,
        return_required=eligibility.return_required,
        approved_by=approved_by,
    )


def plan_replacement(facts: ItemFacts, reason: Reason, as_of: date) -> ReplacementPlan:
    eligibility = check_eligibility(facts, reason, as_of)
    _require(facts, eligibility, Remedy.REPLACEMENT)
    assert eligibility.rule is not None
    return ReplacementPlan(rule=eligibility.rule, return_required=eligibility.return_required)


def plan_cancel(
    order_status: OrderStatus,
    remaining_by_item: dict[int, int],
    order_refunded_cents: int,
    approved_by: str | None = None,
) -> CancelPlan:
    """R1: cancel an unshipped order and refund what is left on every line."""
    if order_status is not OrderStatus.PLACED:
        raise PolicyError(
            "order_not_cancellable",
            f"Only an order that hasn't shipped can be cancelled; this one is {order_status}.",
            status=str(order_status),
        )
    refunds = {item: cents for item, cents in remaining_by_item.items() if cents > 0}
    total = sum(refunds.values())
    if needs_approval(order_refunded_cents, total) and not approved_by:
        raise PolicyError(
            "approval_required",
            f"Cancelling refunds {usd(total)}, which takes the order over "
            f"{usd(APPROVAL_THRESHOLD_CENTS)}: "
            "a manager must approve it.",
            order_refunded_cents=order_refunded_cents,
            amount_cents=total,
            threshold_cents=APPROVAL_THRESHOLD_CENTS,
        )
    return CancelPlan(refunds=refunds, total_cents=total, approved_by=approved_by)
