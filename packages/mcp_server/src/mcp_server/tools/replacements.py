"""`create_replacement`: ship a replacement for one order line instead of refunding it (R2).

Same pattern as `issue_refund`: the model names the line and the reason, the server supplies
the case and the key (`idempotency_key(case, "create_replacement", order_item_id)`), and the
store decides. A replacement covers the whole line, so there is no quantity. `reason` is left
out of the key on purpose: a different reason for the same line in the same case is a 409
(`idempotency_conflict`), not a second replacement.

Each item gets one remedy (R9, #46): the store refuses a second replacement from any case
(`already_replaced`), and a replacement for an item that was partly refunded.
"""

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from mcp_server.cases import idempotency_key
from mcp_server.context import ToolContext, require_case, store
from mcp_server.errors import store_errors
from mcp_server.store_client import Written
from mcp_server.store_models import Reason, ReplacementCreate, ReplacementOut, ReplacementStatus
from mcp_server.tools.eligibility import REASONS

TOOL = "create_replacement"


class CreatedReplacement(BaseModel):
    replacement_id: int
    order_item_id: int
    status: ReplacementStatus
    rule: str = Field(description="The policy rule it was granted under (R2).")
    return_required: bool = Field(description="The customer must send the broken item back.")
    return_id: int | None = Field(description="The return to expect, when one is required.")
    replayed: bool = Field(
        description="True when this case had already replaced this item: nothing new happened."
    )
    summary: str


def created(written: Written[ReplacementOut]) -> CreatedReplacement:
    out = written.value
    if written.replayed:
        summary = (
            f"Already replaced in this case: replacement {out.replacement_id}. Nothing new "
            "was sent this time; don't replace this item again."
        )
    else:
        summary = (
            f"A replacement for item {out.order_item_id} is on its way under {out.rule} "
            f"(replacement {out.replacement_id})."
        )
    if out.return_ is not None:
        summary += f" The customer must send the item back (return {out.return_.return_id})."
    return CreatedReplacement(
        replacement_id=out.replacement_id,
        order_item_id=out.order_item_id,
        status=out.status,
        rule=out.rule,
        return_required=out.return_ is not None,
        return_id=out.return_.return_id if out.return_ is not None else None,
        replayed=written.replayed,
        summary=summary,
    )


def register(server: MCPServer) -> None:
    @server.tool(
        title="Send a replacement",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,  # stock leaves the store
            idempotent_hint=True,  # the same item in the same case is replaced once
            open_world_hint=False,
        ),
    )
    async def create_replacement(
        ctx: ToolContext,
        case_id: Annotated[
            str, Field(min_length=1, description="The case_id open_case returned for the ticket.")
        ],
        order_item_id: Annotated[
            int,
            Field(ge=1, description="An item's order_item_id from get_order, not an order_id."),
        ],
        reason: Annotated[Reason, Field(description=REASONS)],
    ) -> CreatedReplacement:
        """Send the customer a new one of an item instead of refunding it.

        Use it when check_refund_eligibility lists replacement among the remedies and the
        customer would rather have a new one than their money back (only damaged or
        defective items, within 30 days). It replaces the whole line. Each item gets one
        remedy: an item that was replaced can't be refunded or replaced again, and one that
        was partly refunded can't be replaced. The store checks again and refuses a
        replacement it doesn't allow.

        Calling it again with the same item in the same case is safe: one replacement is sent,
        and the result says replayed.
        """
        case = await require_case(ctx, case_id)
        key = idempotency_key(case, TOOL, order_item_id)
        body = ReplacementCreate(order_item_id=order_item_id, reason=reason)
        with store_errors(
            not_found=(
                "Check the order_item_id: it is an item's id from get_order or list_orders, "
                "not an order_id."
            )
        ):
            written = await store(ctx).create_replacement(
                body, case_id=case.case_id, idempotency_key=key
            )
        return created(written)
