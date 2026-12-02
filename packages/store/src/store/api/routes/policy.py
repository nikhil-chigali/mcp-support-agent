from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query

from store.api.deps import ApiKeyName
from store.api.errors import ErrorCode, error_responses
from store.api.schemas import EligibilityOut, PolicyText
from store.policy import Reason

router = APIRouter(tags=["policy"])


@router.get(
    "/order-items/{order_item_id}/eligibility",
    responses=error_responses(ErrorCode.NOT_FOUND),
)
def check_eligibility(
    caller: ApiKeyName,
    order_item_id: int,
    reason: Reason,
    as_of: Annotated[
        date | None,
        Query(description="The ticket's created_at date. Defaults to the store clock."),
    ] = None,
) -> EligibilityOut:
    """Which rule applies to this item for this reason, and the most that can be paid.

    Read-only. An ineligible item is a 200 with ``eligible: false``, never an error.
    """
    raise NotImplementedError


@router.get("/policy/refunds")
def get_refund_policy(caller: ApiKeyName) -> PolicyText:
    """The refund policy (R1-R8) as markdown, for the agent and for customers."""
    raise NotImplementedError
