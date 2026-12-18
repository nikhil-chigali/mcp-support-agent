"""The three writes that move money or stock. Each one re-runs the policy itself.

Every write here takes the same path, in one transaction:

1. claim the Idempotency-Key, or replay the first response (store.api.writes);
2. lock the order row (SELECT ... FOR UPDATE), then read the facts, so a concurrent
   write to the same order waits and then sees this one's refunds (R7);
3. ask policy.py for a plan: it refuses with a PolicyError, or says exactly what to write;
4. write the rows, audit, commit.

Whatever the caller sends, the amount ceiling, `rule` and `method` come from the policy.
The routes return a Response (a fresh one, or a replay); `response_model` keeps the
schema in the OpenAPI spec.
"""

from typing import Annotated

from fastapi import APIRouter, Body
from fastapi.responses import Response

from store import policy
from store.api import views
from store.api.errors import ErrorCode, error_responses
from store.api.schemas import (
    CancelOut,
    CancelRequest,
    RefundCreate,
    RefundOut,
    ReplacementCreate,
    ReplacementOut,
    ReturnInfo,
)
from store.api.writes import IdempotentWriteContext
from store.models import (
    OrderStatus,
    Refund,
    RefundMethod,
    Replacement,
    ReplacementStatus,
    Return,
    ReturnStatus,
)

router = APIRouter(tags=["money"])

CANCEL_REASON = "cancelled"


def return_info(ret: Return | None) -> ReturnInfo | None:
    return None if ret is None else ReturnInfo(return_id=ret.id, status=ret.status)


@router.post(
    "/refunds",
    status_code=201,
    response_model=RefundOut,
    responses=error_responses(
        ErrorCode.NOT_FOUND,
        ErrorCode.APPROVAL_REQUIRED,
        ErrorCode.ALREADY_REFUNDED,
        ErrorCode.ALREADY_REPLACED,
        ErrorCode.IDEMPOTENCY_CONFLICT,
        ErrorCode.NOT_ELIGIBLE,
        ErrorCode.AMOUNT_EXCEEDS_MAX,
        ErrorCode.REMEDY_NOT_ALLOWED,
    ),
)
def create_refund(write: IdempotentWriteContext, body: RefundCreate) -> Response:
    """Refund or store credit for one item. ``method`` and ``rule`` come from the policy.

    A repeat with the same Idempotency-Key and body replays the first response.
    """
    # 1. Input and key: claim the Idempotency-Key, or replay the first response.
    if replay := write.claim(body):
        return replay
    as_of = views.resolve_as_of(body.as_of, write.now)

    # 2. Lock the order row, then read the line and the order's refund total.
    loaded = views.load_item(write.session, body.order_item_id, lock=True)

    # 3. Ask the policy for a plan: it refuses (PolicyError), or says what to write.
    plan = policy.plan_refund(loaded.facts, body.reason, as_of, body.amount_cents, body.approved_by)

    # 4. Write the rows the plan names, audit, commit.
    refund = Refund(
        order_item_id=loaded.item.id,
        amount_cents=plan.amount_cents,
        method=plan.method,
        reason=body.reason,
        rule=plan.rule,
        approved_by=plan.approved_by,
        created_at=write.now,
    )
    loaded.item.refunded_cents += plan.amount_cents
    write.session.add(refund)
    write.session.flush()
    ret = None
    if plan.return_required:
        ret = Return(
            order_item_id=loaded.item.id,
            refund_id=refund.id,
            status=ReturnStatus.AWAITING,
            created_at=write.now,
        )
        write.session.add(ret)
        write.session.flush()

    write.audit("refund.create", refund, body)
    return write.finish(
        RefundOut(
            refund_id=refund.id,
            order_item_id=loaded.item.id,
            amount_cents=refund.amount_cents,
            method=refund.method,
            rule=refund.rule,
            approved_by=refund.approved_by,
            return_=return_info(ret),
            item_refunded_total_cents=loaded.item.refunded_cents,
        )
    )


@router.post(
    "/orders/{order_id}/cancel",
    response_model=CancelOut,
    responses=error_responses(
        ErrorCode.NOT_FOUND,
        ErrorCode.APPROVAL_REQUIRED,
        ErrorCode.ORDER_NOT_CANCELLABLE,
        ErrorCode.IDEMPOTENCY_CONFLICT,
    ),
)
def cancel_order(
    write: IdempotentWriteContext,
    order_id: int,
    body: Annotated[CancelRequest | None, Body()] = None,
) -> Response:
    """Cancel an unshipped order and refund every item in full (R1).

    The body is needed only for ``approved_by`` when the order total is over $200 (R7).
    """
    # 1. Input and key: claim the Idempotency-Key, or replay the first response.
    body = body or CancelRequest()  # no body and {} are the same request
    if replay := write.claim(body):
        return replay

    # 2. Lock the order row, then read its lines.
    order = views.get_order_for_update(write.session, order_id)
    items = views.order_items(write.session, order_id)

    # 3. Ask the policy for a plan: it refuses (PolicyError), or says what to refund.
    plan = policy.plan_cancel(
        order.status,
        {item.id: item.qty * item.unit_price_cents - item.refunded_cents for item in items},
        views.order_refunded_cents(write.session, order_id),
        body.approved_by,
    )

    # 4. Write the rows the plan names, audit, commit.
    order.status = OrderStatus.CANCELLED
    order.cancelled_at = write.now
    refunds = []
    for item in items:
        amount = plan.refunds.get(item.id)
        if not amount:
            continue
        item.refunded_cents += amount
        refunds.append(
            Refund(
                order_item_id=item.id,
                amount_cents=amount,
                method=RefundMethod.ORIGINAL_PAYMENT,
                reason=CANCEL_REASON,
                rule=plan.rule,
                approved_by=plan.approved_by,
                created_at=write.now,
            )
        )
    write.session.add_all(refunds)
    write.session.flush()

    write.audit("order.cancel", order, body)
    return write.finish(
        CancelOut(
            order=views.order_detail(write.session, order),
            refunds=[views.refund_record(r, order_id) for r in refunds],
            total_refunded_cents=plan.total_cents,
        )
    )


@router.post(
    "/replacements",
    status_code=201,
    response_model=ReplacementOut,
    responses=error_responses(
        ErrorCode.NOT_FOUND,
        ErrorCode.ALREADY_REFUNDED,
        ErrorCode.ALREADY_REPLACED,
        ErrorCode.IDEMPOTENCY_CONFLICT,
        ErrorCode.NOT_ELIGIBLE,
        ErrorCode.REMEDY_NOT_ALLOWED,
    ),
)
def create_replacement(write: IdempotentWriteContext, body: ReplacementCreate) -> Response:
    """Ship a replacement for one item (R2 only). Opens a return if the unit cost $50+."""
    # 1. Input and key: claim the Idempotency-Key, or replay the first response.
    if replay := write.claim(body):
        return replay
    as_of = views.resolve_as_of(body.as_of, write.now)

    # 2. Lock the order row, then read the line.
    loaded = views.load_item(write.session, body.order_item_id, lock=True)

    # 3. Ask the policy for a plan: it refuses (PolicyError), or says what to write.
    plan = policy.plan_replacement(loaded.facts, body.reason, as_of)

    # 4. Write the rows the plan names, audit, commit.
    replacement = Replacement(
        order_item_id=loaded.item.id, status=ReplacementStatus.CREATED, created_at=write.now
    )
    write.session.add(replacement)
    write.session.flush()
    ret = None
    if plan.return_required:
        ret = Return(
            order_item_id=loaded.item.id,
            replacement_id=replacement.id,
            status=ReturnStatus.AWAITING,
            created_at=write.now,
        )
        write.session.add(ret)
        write.session.flush()

    write.audit("replacement.create", replacement, body)
    return write.finish(
        ReplacementOut(
            replacement_id=replacement.id,
            order_item_id=loaded.item.id,
            status=replacement.status,
            rule=plan.rule,
            return_=return_info(ret),
        )
    )
