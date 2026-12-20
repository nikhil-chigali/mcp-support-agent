"""`cancel_order`: cancel an order that hasn't shipped, refunding every line in full (R1).

Same pattern as `issue_refund`: the model names the order, the server supplies the case and
the key (`idempotency_key(case, "cancel_order", order_id)`), and the store decides. A repeat
in the same case replays the first cancellation (`replayed`), so nothing is refunded twice.
The store refuses a shipped, delivered or already cancelled order (`order_not_cancellable`,
with its `status`), and one whose refunds would take the order over $200 needs a manager
(`approval_required`, a refusal until Phase 4).
"""

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from mcp_server.cases import idempotency_key
from mcp_server.context import ToolContext, require_case, store
from mcp_server.errors import store_errors
from mcp_server.store_client import Written
from mcp_server.store_models import CancelOut, OrderStatus, RefundMethod

TOOL = "cancel_order"


class CancelRefund(BaseModel):
    refund_id: int
    order_item_id: int
    amount_cents: int
    method: RefundMethod
    rule: str


class CancelledOrder(BaseModel):
    order_id: int
    status: OrderStatus
    refunds: list[CancelRefund] = Field(description="One refund per line that had money left.")
    total_refunded_cents: int = Field(description="Refunded by this cancellation. Integer cents.")
    replayed: bool = Field(
        description="True when this case had already cancelled the order: nothing new happened."
    )
    summary: str


def cancelled(written: Written[CancelOut]) -> CancelledOrder:
    out = written.value
    order_id = out.order.id
    if written.replayed:
        summary = (
            f"Order {order_id} was already cancelled in this case, refunding "
            f"{out.total_refunded_cents} cents. Nothing new was refunded this time."
        )
    else:
        summary = (
            f"Cancelled order {order_id} and refunded {out.total_refunded_cents} cents "
            f"to the original payment, over {len(out.refunds)} refund(s)."
        )
    return CancelledOrder(
        order_id=order_id,
        status=out.order.status,
        refunds=[
            CancelRefund(
                refund_id=r.id,
                order_item_id=r.order_item_id,
                amount_cents=r.amount_cents,
                method=r.method,
                rule=r.rule,
            )
            for r in out.refunds
        ],
        total_refunded_cents=out.total_refunded_cents,
        replayed=written.replayed,
        summary=summary,
    )


def register(server: MCPServer) -> None:
    @server.tool(
        title="Cancel an order",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,  # the order is cancelled and refunded
            idempotent_hint=True,  # the same order in the same case is cancelled once
            open_world_hint=False,
        ),
    )
    async def cancel_order(
        ctx: ToolContext,
        case_id: Annotated[
            str, Field(min_length=1, description="The case_id open_case returned for the ticket.")
        ],
        order_id: Annotated[
            int, Field(ge=1, description="The order's order_id from list_orders or get_order.")
        ],
    ) -> CancelledOrder:
        """Cancel a whole order that hasn't shipped yet, refunding every item in full.

        Use it only when get_order shows the order's status is placed and the customer wants
        the whole order called off. Once it has shipped it can't be cancelled (the store
        refuses): use check_refund_eligibility and issue_refund for its items instead. This
        cancels every line; there is no partial cancel.

        Calling it again with the same order in the same case is safe: the order is cancelled
        and refunded once, and the result says replayed. A cancellation whose refunds take
        the order's total over $200 needs a manager's approval, which this tool can't get
        yet: it is refused.
        """
        case = await require_case(ctx, case_id)
        key = idempotency_key(case, TOOL, order_id)
        with store_errors(
            not_found="Check the order_id: list_orders gives it, and it is not an item's id."
        ):
            written = await store(ctx).cancel_order(
                order_id, case_id=case.case_id, idempotency_key=key
            )
        return cancelled(written)
