"""`issue_refund`: refund one order line, at most once per case.

The model chooses what to refund (the item, the amount, the reason); everything that makes
the write safe comes from the server. The idempotency key is derived from the case, the item
and the amount (`idempotency_key`), so calling the tool twice with the same arguments in one
case refunds once: the store replays its first answer, and the result says so (`replayed`).

The store decides the rest: whether the refund is allowed, the rule, the method (original
payment or store credit) and the maximum. A refusal (`not_eligible`, `already_refunded`,
`amount_exceeds_max`, `approval_required`, `idempotency_conflict`) is an `isError` result with
the store's numbers in it.

Not yet: `approved_by` (a manager's answer, Phase 4's `input_required`; until then a refund
that needs approval is refused) and `as_of` (the ticket's filing date, Phase 4). The model can
set neither.
"""

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from mcp_server.cases import idempotency_key
from mcp_server.context import ToolContext, require_case, store
from mcp_server.errors import store_errors
from mcp_server.store_client import Written
from mcp_server.store_models import Reason, RefundCreate, RefundMethod, RefundOut
from mcp_server.tools.eligibility import REASONS

TOOL = "issue_refund"


class IssuedRefund(BaseModel):
    refund_id: int
    order_item_id: int
    amount_cents: int = Field(description="Refunded by this refund. Integer cents.")
    method: RefundMethod = Field(description="How it is paid back; the store's policy chose.")
    rule: str = Field(description="The policy rule it was granted under (R1-R5).")
    return_required: bool = Field(description="The customer must send the item back.")
    return_id: int | None = Field(description="The return to expect, when one is required.")
    item_refunded_total_cents: int = Field(description="Refunded on this line so far, in all.")
    replayed: bool = Field(
        description="True when this case had already made this refund: nothing new happened."
    )
    summary: str


def issued(written: Written[RefundOut]) -> IssuedRefund:
    refund = written.value
    if written.replayed:
        summary = (
            f"Already refunded in this case: refund {refund.refund_id}, "
            f"{refund.amount_cents} cents. Nothing new was refunded this time; don't refund "
            "this item again."
        )
    else:
        summary = (
            f"Refunded {refund.amount_cents} cents for item {refund.order_item_id} to "
            f"{refund.method} under {refund.rule} (refund {refund.refund_id})."
        )
    if refund.return_ is not None:
        summary += f" The customer must send the item back (return {refund.return_.return_id})."
    return IssuedRefund(
        refund_id=refund.refund_id,
        order_item_id=refund.order_item_id,
        amount_cents=refund.amount_cents,
        method=refund.method,
        rule=refund.rule,
        return_required=refund.return_ is not None,
        return_id=refund.return_.return_id if refund.return_ is not None else None,
        item_refunded_total_cents=refund.item_refunded_total_cents,
        replayed=written.replayed,
        summary=summary,
    )


def register(server: MCPServer) -> None:
    @server.tool(
        title="Issue a refund",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,  # money leaves the store
            idempotent_hint=True,  # the same arguments in the same case refund once
            open_world_hint=False,
        ),
    )
    async def issue_refund(
        ctx: ToolContext,
        case_id: Annotated[
            str, Field(min_length=1, description="The case_id open_case returned for the ticket.")
        ],
        order_item_id: Annotated[
            int,
            Field(ge=1, description="An item's order_item_id from get_order, not an order_id."),
        ],
        amount_cents: Annotated[
            int,
            Field(
                gt=0,
                description=(
                    "How much to refund, in integer cents (4999 = $49.99); at most the "
                    "max_refund_cents check_refund_eligibility gave."
                ),
            ),
        ],
        reason: Annotated[Reason, Field(description=REASONS)],
    ) -> IssuedRefund:
        """Refund one order item. This moves money: only after check_refund_eligibility.

        Use it when check_refund_eligibility says the item is eligible and refund is one of
        its remedies, for no more than its max_refund_cents. The store checks everything
        again and chooses the rule and the method (original payment or store credit); it
        refuses a refund it doesn't allow, with the reason and the numbers.

        Calling it again with the same arguments in the same case is safe: the refund happens
        once, and the result says replayed. A refund that takes the order's total refunded
        over $200 needs a manager's approval, which this tool can't get yet: it is refused.
        """
        case = await require_case(ctx, case_id)
        key = idempotency_key(case, TOOL, order_item_id, amount_cents)
        body = RefundCreate(order_item_id=order_item_id, amount_cents=amount_cents, reason=reason)
        with store_errors(
            not_found=(
                "Check the order_item_id: it is an item's id from get_order or list_orders, "
                "not an order_id."
            )
        ):
            written = await store(ctx).create_refund(
                body, case_id=case.case_id, idempotency_key=key
            )
        return issued(written)
