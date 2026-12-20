"""`check_refund_eligibility`: what the refund policy allows for one item and reason.

The store decides (R1-R9 live in its `policy.py`); this tool only asks. The store recomputes
the same verdict on every refund and refuses anything above `max_refund_cents`, so this is a
preview the model plans with, not a permission it holds.

The tool takes the case, and the server sends the case's `as_of` (the date the ticket was
filed, #52), so an item is judged on the day the customer wrote in, not the store's today.
The model never supplies it.
"""

from datetime import date
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from mcp_server.cases import CaseId
from mcp_server.context import ToolContext, require_case, store
from mcp_server.errors import store_errors
from mcp_server.store_models import Eligibility, Reason, RefundMethod, Remedy

REASONS = (
    "Why the customer wants a refund: damaged (arrived broken), defective (stopped working "
    "in use), changed_mind, or not_delivered (late or lost)."
)


class RefundEligibility(BaseModel):
    order_item_id: int
    reason: Reason
    as_of: date = Field(description="The date the policy was judged on.")
    eligible: bool
    rule: str | None = Field(description="The policy rule that applies (R1-R9); null if none.")
    remedies: list[Remedy] = Field(description="What may be offered; empty when not eligible.")
    method: RefundMethod | None = Field(description="How a refund would be paid.")
    paid_cents: int = Field(description="Paid for the line. Integer cents.")
    already_refunded_cents: int
    restocking_fee_cents: int = Field(description="Kept back from a refund (R3).")
    max_refund_cents: int = Field(description="The most that may be refunded now.")
    return_required: bool = Field(description="The customer must send the item back.")
    requires_manager_approval: bool = Field(
        description="A refund this large needs a manager's approval (R7)."
    )
    explanation: str = Field(description="The store's reasoning, fit to paraphrase.")


def verdict(eligibility: Eligibility) -> RefundEligibility:
    return RefundEligibility.model_validate(eligibility, from_attributes=True)


def register(server: MCPServer) -> None:
    @server.tool(
        title="Check refund eligibility",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def check_refund_eligibility(
        ctx: ToolContext,
        case_id: CaseId,
        order_item_id: Annotated[
            int,
            Field(ge=1, description="An item's order_item_id from get_order, not an order_id."),
        ],
        reason: Annotated[Reason, Field(description=REASONS)],
    ) -> RefundEligibility:
        """Ask the store what the refund policy allows for one item and reason.

        Call this before offering any refund or replacement, and offer only what it allows:
        one of the remedies, never more than max_refund_cents. It says which rule applies,
        whether the item must be returned, and whether a manager must approve. The store
        checks again on every refund and refuses anything above the maximum.

        An ineligible item is a normal result (eligible false, with the explanation), not an
        error. Amounts are integer cents.
        """
        case = await require_case(ctx, case_id)
        with store_errors(
            not_found=(
                "Check the order_item_id: it is an item's id from get_order or list_orders, "
                "not an order_id."
            )
        ):
            eligibility = await store(ctx).check_eligibility(
                order_item_id, reason, as_of=case.as_of
            )
        return verdict(eligibility)
