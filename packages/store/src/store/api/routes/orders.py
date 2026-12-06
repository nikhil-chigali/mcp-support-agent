from typing import Annotated

from fastapi import APIRouter, Query

from store.api import views
from store.api.deps import ApiKeyName, DbSession
from store.api.errors import ErrorCode, error_responses
from store.api.schemas import OrderDetail, OrderList
from store.models import OrderStatus

router = APIRouter(prefix="/orders", tags=["orders"])


@router.get("", responses=error_responses(ErrorCode.NOT_FOUND))
def list_orders(
    caller: ApiKeyName,
    session: DbSession,
    customer_id: Annotated[int, Query(description="Required: orders are listed per customer.")],
    status: OrderStatus | None = None,
) -> OrderList:
    """A customer's orders with item summaries, newest first.

    An unknown customer is 404, not an empty list, so a wrong id can't pass for a
    customer with no orders.
    """
    views.get_customer(session, customer_id)
    orders = views.list_orders(session, customer_id, status)
    return OrderList(orders=views.order_summaries(session, orders))


@router.get("/{order_id}", responses=error_responses(ErrorCode.NOT_FOUND))
def get_order(caller: ApiKeyName, session: DbSession, order_id: int) -> OrderDetail:
    """The full order: items, dates, refunds, returns and replacements."""
    return views.order_detail(session, views.get_order(session, order_id))
