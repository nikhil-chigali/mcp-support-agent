from typing import Annotated

from fastapi import APIRouter, Query

from store.api.deps import ApiKeyName
from store.api.errors import ErrorCode, error_responses
from store.api.schemas import OrderDetail, OrderList
from store.models import OrderStatus

router = APIRouter(prefix="/orders", tags=["orders"])


@router.get("")
def list_orders(
    caller: ApiKeyName,
    customer_id: Annotated[int, Query(description="Required: orders are listed per customer.")],
    status: OrderStatus | None = None,
) -> OrderList:
    """A customer's orders with item summaries, newest first."""
    raise NotImplementedError


@router.get("/{order_id}", responses=error_responses(ErrorCode.NOT_FOUND))
def get_order(caller: ApiKeyName, order_id: int) -> OrderDetail:
    """The full order: items, dates, refunds, returns and replacements."""
    raise NotImplementedError
