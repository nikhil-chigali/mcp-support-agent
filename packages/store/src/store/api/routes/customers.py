from typing import Annotated

from fastapi import APIRouter, Query

from store.api import views
from store.api.deps import ApiKeyName, DbSession
from store.api.errors import ApiError, ErrorCode, error_responses
from store.api.schemas import Customer, CustomerHistory, CustomerList

router = APIRouter(prefix="/customers", tags=["customers"])


@router.get("")
def find_customers(
    caller: ApiKeyName,
    session: DbSession,
    email: Annotated[str | None, Query(description="Exact match, case-insensitive.")] = None,
    name: Annotated[
        str | None, Query(min_length=2, description="Partial match; may return several.")
    ] = None,
) -> CustomerList:
    """Find customers by email or by name. Send exactly one of the two.

    An empty list is not an error: the agent asks the customer instead.
    """
    if (email is None) == (name is None):
        raise ApiError(ErrorCode.VALIDATION_ERROR, "Send exactly one of email or name.")
    if email is not None:
        found = views.find_customers_by_email(session, email)
    else:
        assert name is not None
        found = views.find_customers_by_name(session, name)
    return CustomerList(customers=[views.customer_out(c) for c in found])


@router.get("/{customer_id}", responses=error_responses(ErrorCode.NOT_FOUND))
def get_customer(caller: ApiKeyName, session: DbSession, customer_id: int) -> Customer:
    return views.customer_out(views.get_customer(session, customer_id))


@router.get("/{customer_id}/history", responses=error_responses(ErrorCode.NOT_FOUND))
def get_customer_history(
    caller: ApiKeyName, session: DbSession, customer_id: int
) -> CustomerHistory:
    """Orders, refunds and tickets for one customer, newest first."""
    return views.customer_history(session, views.get_customer(session, customer_id))
