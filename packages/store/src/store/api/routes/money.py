"""The three writes that move money or stock. Each one re-runs the policy itself.

All three need Idempotency-Key and X-Case-Id: a retried call must not pay twice,
and every change must trace back to the case that caused it.
"""

from typing import Annotated

from fastapi import APIRouter, Body

from store.api.deps import ApiKeyName, CaseId, IdempotencyKey
from store.api.errors import ErrorCode, error_responses
from store.api.schemas import (
    CancelOut,
    CancelRequest,
    RefundCreate,
    RefundOut,
    ReplacementCreate,
    ReplacementOut,
)

router = APIRouter(tags=["money"])


@router.post(
    "/refunds",
    status_code=201,
    responses=error_responses(
        ErrorCode.NOT_FOUND,
        ErrorCode.APPROVAL_REQUIRED,
        ErrorCode.ALREADY_REFUNDED,
        ErrorCode.IDEMPOTENCY_CONFLICT,
        ErrorCode.NOT_ELIGIBLE,
        ErrorCode.AMOUNT_EXCEEDS_MAX,
        ErrorCode.REMEDY_NOT_ALLOWED,
    ),
)
def create_refund(
    caller: ApiKeyName,
    case_id: CaseId,
    idempotency_key: IdempotencyKey,
    body: RefundCreate,
) -> RefundOut:
    """Refund or store credit for one item. ``method`` and ``rule`` come from the policy.

    A repeat with the same Idempotency-Key and body returns the first refund with 200.
    """
    raise NotImplementedError


@router.post(
    "/orders/{order_id}/cancel",
    responses=error_responses(
        ErrorCode.NOT_FOUND,
        ErrorCode.APPROVAL_REQUIRED,
        ErrorCode.ORDER_NOT_CANCELLABLE,
        ErrorCode.IDEMPOTENCY_CONFLICT,
    ),
)
def cancel_order(
    caller: ApiKeyName,
    case_id: CaseId,
    idempotency_key: IdempotencyKey,
    order_id: int,
    body: Annotated[CancelRequest | None, Body()] = None,
) -> CancelOut:
    """Cancel an unshipped order and refund every item in full (R1).

    The body is needed only for ``approved_by`` when the order total is over $200 (R7).
    """
    raise NotImplementedError


@router.post(
    "/replacements",
    status_code=201,
    responses=error_responses(
        ErrorCode.NOT_FOUND,
        ErrorCode.ALREADY_REFUNDED,
        ErrorCode.IDEMPOTENCY_CONFLICT,
        ErrorCode.NOT_ELIGIBLE,
        ErrorCode.REMEDY_NOT_ALLOWED,
    ),
)
def create_replacement(
    caller: ApiKeyName,
    case_id: CaseId,
    idempotency_key: IdempotencyKey,
    body: ReplacementCreate,
) -> ReplacementOut:
    """Ship a replacement for one item (R2 only). Opens a return if the unit cost $50+."""
    raise NotImplementedError
