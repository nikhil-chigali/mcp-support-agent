"""`list_orders` and `get_order`: which order a ticket is about, and what's been done to it.

Tickets carry no order id on purpose, so the model matches the ticket to an order by its items
and dates. The results rename the store's bare `id` fields (`order_id`, `order_item_id`,
`refund_id`, ...): the model passes these ids between tools, and an order's id taken for an
item's is the easiest mistake to make.

Both take the case (`case_id`, checked before any store call; #52), so their calls are logged
against it. Amounts are integer cents, as the store sends them.
"""

from datetime import date, datetime
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from mcp_server.cases import CaseId
from mcp_server.context import ToolContext, require_case, store
from mcp_server.errors import store_errors
from mcp_server.store_models import (
    OrderDetail,
    OrderStatus,
    OrderSummary,
    RefundMethod,
    ReplacementStatus,
    ReturnStatus,
)

CENTS = "Integer cents (4999 = $49.99)."


class OrderLine(BaseModel):
    order_item_id: int = Field(description="Pass this to check_refund_eligibility.")
    sku: str
    name: str
    qty: int


class OrderOverview(BaseModel):
    order_id: int
    status: OrderStatus
    placed_at: datetime
    shipped_at: datetime | None
    delivered_at: datetime | None
    expected_by: date = Field(description="The promised delivery date.")
    cancelled_at: datetime | None
    total_cents: int = Field(description=CENTS)
    refunded_cents: int = Field(description=f"Refunded so far, all items. {CENTS}")
    items: list[OrderLine]


class CustomerOrders(BaseModel):
    customer_id: int
    orders: list[OrderOverview] = Field(description="Newest first; empty when none.")
    summary: str = Field(description="What was found and what to do next.")


class Item(BaseModel):
    order_item_id: int = Field(description="Pass this to check_refund_eligibility.")
    sku: str
    name: str
    qty: int
    unit_price_cents: int
    paid_cents: int = Field(description=f"Paid for the line (all units). {CENTS}")
    refunded_cents: int
    remaining_cents: int = Field(description=f"Paid and not yet refunded. {CENTS}")


class Refund(BaseModel):
    refund_id: int
    order_item_id: int
    amount_cents: int
    method: RefundMethod
    reason: str
    rule: str = Field(description="The policy rule it was paid under (R1-R5).")
    approved_by: str | None = Field(description="The manager who approved it, if one did.")
    created_at: datetime


class Return(BaseModel):
    return_id: int
    order_item_id: int
    refund_id: int | None = Field(description="The refund that asked for this return, if any.")
    replacement_id: int | None = Field(
        description="The replacement that asked for this return, if any."
    )
    status: ReturnStatus
    created_at: datetime


class Replacement(BaseModel):
    replacement_id: int
    order_item_id: int
    status: ReplacementStatus
    created_at: datetime


class Order(BaseModel):
    order_id: int
    customer_id: int
    status: OrderStatus
    placed_at: datetime
    shipped_at: datetime | None
    delivered_at: datetime | None
    expected_by: date = Field(description="The promised delivery date.")
    cancelled_at: datetime | None
    total_cents: int = Field(description=CENTS)
    refunded_cents: int = Field(description=f"Refunded so far, all items. {CENTS}")
    items: list[Item]
    refunds: list[Refund] = Field(description="Refunds already paid, oldest first.")
    returns: list[Return]
    replacements: list[Replacement]


def overview(order: OrderSummary) -> OrderOverview:
    return OrderOverview(
        order_id=order.id,
        status=order.status,
        placed_at=order.placed_at,
        shipped_at=order.shipped_at,
        delivered_at=order.delivered_at,
        expected_by=order.expected_by,
        cancelled_at=order.cancelled_at,
        total_cents=order.total_cents,
        refunded_cents=order.refunded_cents,
        items=[
            OrderLine(order_item_id=i.order_item_id, sku=i.sku, name=i.name, qty=i.qty)
            for i in order.items
        ],
    )


def customer_orders(
    customer_id: int, orders: list[OrderSummary], *, status: OrderStatus | None
) -> CustomerOrders:
    which = f"{status} orders" if status else "orders"
    if not orders:
        summary = f"Customer {customer_id} has no {which}."
    elif len(orders) == 1:
        summary = f"One {which.removesuffix('s')}: order_id {orders[0].id}."
    else:
        summary = (
            f"{len(orders)} {which}, newest first. Match the ticket to one by its items and "
            "dates; if more than one fits, ask the customer which order they mean."
        )
    return CustomerOrders(
        customer_id=customer_id, orders=[overview(o) for o in orders], summary=summary
    )


def full_order(order: OrderDetail) -> Order:
    return Order(
        order_id=order.id,
        customer_id=order.customer_id,
        status=order.status,
        placed_at=order.placed_at,
        shipped_at=order.shipped_at,
        delivered_at=order.delivered_at,
        expected_by=order.expected_by,
        cancelled_at=order.cancelled_at,
        total_cents=order.total_cents,
        refunded_cents=order.refunded_cents,
        items=[
            Item(
                order_item_id=i.id,
                sku=i.sku,
                name=i.name,
                qty=i.qty,
                unit_price_cents=i.unit_price_cents,
                paid_cents=i.paid_cents,
                refunded_cents=i.refunded_cents,
                remaining_cents=i.remaining_cents,
            )
            for i in order.items
        ],
        refunds=[
            Refund(
                refund_id=r.id,
                order_item_id=r.order_item_id,
                amount_cents=r.amount_cents,
                method=r.method,
                reason=r.reason,
                rule=r.rule,
                approved_by=r.approved_by,
                created_at=r.created_at,
            )
            for r in order.refunds
        ],
        returns=[
            Return(
                return_id=r.id,
                order_item_id=r.order_item_id,
                refund_id=r.refund_id,
                replacement_id=r.replacement_id,
                status=r.status,
                created_at=r.created_at,
            )
            for r in order.returns
        ],
        replacements=[
            Replacement(
                replacement_id=r.id,
                order_item_id=r.order_item_id,
                status=r.status,
                created_at=r.created_at,
            )
            for r in order.replacements
        ],
    )


def register(server: MCPServer) -> None:
    @server.tool(
        title="List a customer's orders",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def list_orders(
        ctx: ToolContext,
        case_id: CaseId,
        customer_id: Annotated[int, Field(ge=1, description="From find_customer.")],
        status: Annotated[
            OrderStatus | None,
            Field(description="Only orders in this status. Leave out for all."),
        ] = None,
    ) -> CustomerOrders:
        """List a customer's orders, newest first, each with its items and dates.

        Use this after find_customer to work out which order the ticket is about: match it
        by the items and dates the customer mentions. If more than one order fits, ask the
        customer which one; don't guess. For what was paid and what has already been
        refunded, returned or replaced on an order, use get_order.
        """
        await require_case(ctx, case_id)
        with store_errors(not_found="Check the customer_id: find_customer gives it."):
            orders = await store(ctx).list_orders(customer_id, status=status)
        return customer_orders(customer_id, orders, status=status)

    @server.tool(
        title="Get an order",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def get_order(
        ctx: ToolContext,
        case_id: CaseId,
        order_id: Annotated[int, Field(ge=1, description="From list_orders.")],
    ) -> Order:
        """Get one order in full: each item's price, what was paid, refunded and is still
        refundable (remaining_cents), and every refund, return and replacement so far.

        Use this before proposing anything on an order, to see what has already been done:
        a refund already paid, or a replacement already sent. It doesn't say what the policy
        allows; check_refund_eligibility does. Amounts are integer cents.
        """
        await require_case(ctx, case_id)
        with store_errors(not_found="Check the order_id: list_orders gives the customer's."):
            order = await store(ctx).get_order(order_id)
        return full_order(order)
