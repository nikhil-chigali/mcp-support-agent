from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query

from store.api import views
from store.api.deps import ApiKeyName, DbSession, Now
from store.api.errors import ErrorCode, error_responses
from store.api.schemas import EligibilityOut, PolicyText
from store.policy import Reason
from store.policy import check_eligibility as policy_check
from store.policy_text import render_refund_policy

router = APIRouter(tags=["policy"])


@router.get(
    "/order-items/{order_item_id}/eligibility",
    responses=error_responses(ErrorCode.NOT_FOUND),
)
def check_eligibility(
    caller: ApiKeyName,
    session: DbSession,
    now: Now,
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
    as_of = views.resolve_as_of(as_of, now)
    facts = views.item_facts(session, order_item_id)
    return views.eligibility_out(order_item_id, reason, as_of, policy_check(facts, reason, as_of))


@router.get("/policy/refunds")
def get_refund_policy(caller: ApiKeyName) -> PolicyText:
    """The refund policy (R1-R8) as markdown, for the agent and for customers."""
    return PolicyText(markdown=render_refund_policy())
