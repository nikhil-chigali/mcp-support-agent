from typing import Annotated

from fastapi import APIRouter, Query

from store.api.deps import ApiKeyName
from store.api.errors import ErrorCode, error_responses
from store.api.schemas import Customer, CustomerHistory, CustomerList

router = APIRouter(prefix="/customers", tags=["customers"])


@router.get("")
def find_customers(
    caller: ApiKeyName,
    email: Annotated[str | None, Query(description="Exact match, case-insensitive.")] = None,
    name: Annotated[
        str | None, Query(min_length=2, description="Partial match; may return several.")
    ] = None,
) -> CustomerList:
    """Find customers by email or by name. Send exactly one of the two.

    An empty list is not an error: the agent asks the customer instead.
    """
    raise NotImplementedError


@router.get("/{customer_id}", responses=error_responses(ErrorCode.NOT_FOUND))
def get_customer(caller: ApiKeyName, customer_id: int) -> Customer:
    raise NotImplementedError


@router.get("/{customer_id}/history", responses=error_responses(ErrorCode.NOT_FOUND))
def get_customer_history(caller: ApiKeyName, customer_id: int) -> CustomerHistory:
    """Orders, refunds and tickets for one customer, newest first."""
    raise NotImplementedError
