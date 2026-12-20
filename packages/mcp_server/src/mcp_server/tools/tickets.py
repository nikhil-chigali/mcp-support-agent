"""`reply_to_ticket` and `escalate_ticket`: the ticket writes, on the case's own ticket.

Neither tool takes a ticket id: the case knows its ticket (`open_case` recorded it), so the
model can't reply to, or escalate, the wrong one. The store enforces the ticket's lifecycle
(Store design §1): a reply is allowed on an open or waiting ticket and sets it to waiting;
escalated and resolved are final, so anything more is 409 `invalid_ticket_state`, which comes
back with the ticket's `status`.

A reply's key is derived from the case and the text (`idempotency_key(case,
"reply_to_ticket", message)`), so a retried reply is posted once (`replayed`). Escalating sets
a state, so the store needs no key: repeating it with the same reason and summary changes
nothing, and a different one is a 409.
"""

from datetime import datetime
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from mcp_server.cases import idempotency_key
from mcp_server.context import ToolContext, require_case, store
from mcp_server.errors import store_errors
from mcp_server.store_client import Written
from mcp_server.store_models import (
    EscalateRequest,
    MessageCreate,
    TicketDetail,
    TicketMessage,
    TicketStatus,
)

REPLY = "reply_to_ticket"
CASE_ID = Field(min_length=1, description="The case_id open_case returned for the ticket.")
ONE_LINE = r"^[^\r\n]*\S[^\r\n]*$"  # not blank, no line breaks


class PostedReply(BaseModel):
    message_id: int
    ticket_id: int
    sent_at: datetime
    replayed: bool = Field(
        description="True when this case had already posted this reply: it wasn't sent again."
    )
    summary: str


class EscalatedTicket(BaseModel):
    ticket_id: int
    status: TicketStatus
    reason: str
    handoff_summary: str = Field(description="The summary the person picking it up reads.")
    escalated_at: datetime
    summary: str


def posted(ticket_id: int, written: Written[TicketMessage]) -> PostedReply:
    message = written.value
    if written.replayed:
        summary = (
            f"This reply was already posted to ticket {ticket_id} in this case "
            f"(message {message.id}); it wasn't sent again."
        )
    else:
        summary = (
            f"Reply posted to ticket {ticket_id} (message {message.id}). The ticket now waits "
            "for the customer."
        )
    return PostedReply(
        message_id=message.id,
        ticket_id=ticket_id,
        sent_at=message.created_at,
        replayed=written.replayed,
        summary=summary,
    )


def escalated(ticket: TicketDetail) -> EscalatedTicket:
    # The store sends the escalation with every escalated ticket (all three columns or none).
    assert ticket.escalation is not None, "an escalated ticket without its escalation"
    return EscalatedTicket(
        ticket_id=ticket.id,
        status=ticket.status,
        reason=ticket.escalation.reason,
        handoff_summary=ticket.escalation.summary,
        escalated_at=ticket.escalation.escalated_at,
        summary=(
            f"Ticket {ticket.id} is with a person now. Escalated is final: don't reply to it "
            "or change anything else on it."
        ),
    )


def register(server: MCPServer) -> None:
    @server.tool(
        title="Reply to the customer",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,  # it undoes nothing, but the customer reads it
            idempotent_hint=True,  # the same text in the same case is posted once
            open_world_hint=True,  # it reaches a real person
        ),
    )
    async def reply_to_ticket(
        ctx: ToolContext,
        case_id: Annotated[str, CASE_ID],
        message: Annotated[
            str,
            Field(
                pattern=r"\S",
                description="The reply exactly as the customer will read it. Plain text.",
            ),
        ],
    ) -> PostedReply:
        """Send the customer a reply on the case's ticket.

        Use it once the outcome is settled (a refund issued, a replacement on its way, or
        why nothing is allowed), or to ask the customer something you need. Say only what
        the store has confirmed: amounts and outcomes from the tools' results, never
        promises. The ticket then waits for the customer.

        Sending the same text again in the same case is safe: it is posted once, and the
        result says replayed. An escalated or resolved ticket can't be replied to.
        """
        case = await require_case(ctx, case_id)
        key = idempotency_key(case, REPLY, message)
        with store_errors():
            written = await store(ctx).post_message(
                case.ticket_id,
                MessageCreate(body=message),
                case_id=case.case_id,
                idempotency_key=key,
            )
        return posted(case.ticket_id, written)

    @server.tool(
        title="Hand the ticket to a person",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,  # the same reason and summary again changes nothing
            open_world_hint=False,
        ),
    )
    async def escalate_ticket(
        ctx: ToolContext,
        case_id: Annotated[str, CASE_ID],
        reason: Annotated[
            str,
            Field(
                pattern=ONE_LINE,
                description="Why a person is needed, in one line (e.g. 'Refund over $200 "
                "needs a manager').",
            ),
        ],
        summary: Annotated[
            str,
            Field(
                pattern=r"\S",
                description="What happened so far, for the person picking it up: who the "
                "customer is, which order and item, what you checked and found.",
            ),
        ],
    ) -> EscalatedTicket:
        """Hand the case's ticket to a person, with a reason and a summary.

        Use it when the policy or the tools can't settle the ticket: a refund that needs a
        manager's approval, a customer you can't identify, a problem no rule covers, or an
        item that was already replaced and broke again. Escalating is final: afterwards the
        ticket can't be replied to, so tell the customer first if they should hear from you.

        Calling it again with the same reason and summary is safe and changes nothing; a
        different one is refused.
        """
        case = await require_case(ctx, case_id)
        body = EscalateRequest(reason=reason, summary=summary)
        with store_errors():
            written = await store(ctx).escalate_ticket(case.ticket_id, body, case_id=case.case_id)
        return escalated(written.value)
