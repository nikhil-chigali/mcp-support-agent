"""`open_case`: start work on a ticket, and get the case id every write needs.

The case id is issued here, by the server; the model only passes it on (see `cases.py`).
The result also carries the ticket itself, including the sender's email: that is what
`find_customer` should search for next.
"""

from datetime import UTC, datetime
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from mcp_server.cases import Case
from mcp_server.context import ToolContext, cases, store
from mcp_server.errors import store_errors
from mcp_server.store_models import MessageAuthor, TicketDetail, TicketStatus

FINAL_STATUSES = frozenset({TicketStatus.RESOLVED, TicketStatus.ESCALATED})


class ThreadMessage(BaseModel):
    author: MessageAuthor
    body: str
    sent_at: datetime


class OpenedCase(BaseModel):
    case_id: str = Field(description="Pass this to every write tool for this ticket.")
    ticket_id: int
    already_open: bool = Field(description="True when this ticket's case was opened earlier.")
    status: TicketStatus
    customer_email: str = Field(description="Who filed the ticket: search find_customer by it.")
    subject: str
    body: str = Field(description="The customer's message that opened the ticket.")
    filed_at: datetime
    messages: list[ThreadMessage] = Field(description="Replies since, oldest first.")
    summary: str = Field(description="What to do next.")


def opened(case: Case, ticket: TicketDetail, *, new: bool) -> OpenedCase:
    if new:
        summary = (
            f"Case {case.case_id} is open for ticket {ticket.id}. Pass this case_id to every "
            "write. Next, find the customer: find_customer with the ticket's customer_email."
        )
    else:
        summary = (
            f"Ticket {ticket.id} already has case {case.case_id}: keep using it, so a repeated "
            "write is recognised as a repeat. Don't open another case for this ticket."
        )
    if ticket.status in FINAL_STATUSES:
        summary += (
            f" The ticket is already {ticket.status}, which is final: it can't be replied to "
            "or changed."
        )
    return OpenedCase(
        case_id=case.case_id,
        ticket_id=ticket.id,
        already_open=not new,
        status=ticket.status,
        customer_email=ticket.customer_email,
        subject=ticket.subject,
        body=ticket.body,
        filed_at=ticket.created_at,
        messages=[
            ThreadMessage(author=m.author, body=m.body, sent_at=m.created_at)
            for m in ticket.messages
        ],
        summary=summary,
    )


def register(server: MCPServer) -> None:
    @server.tool(
        title="Open a case for a ticket",
        annotations=ToolAnnotations(
            read_only_hint=False,  # it records the case, though it changes nothing in the store
            destructive_hint=False,
            idempotent_hint=True,  # the same ticket always gets the same case
            open_world_hint=False,
        ),
    )
    async def open_case(
        ctx: ToolContext,
        ticket_id: Annotated[int, Field(ge=1, description="The ticket you are working on.")],
    ) -> OpenedCase:
        """Start work on a ticket: call this first, once per ticket.

        Returns the ticket (who filed it, what they wrote, the replies so far) and a case_id.
        Every tool that changes something (a refund, a reply) needs that case_id: pass it on
        exactly as given, and never invent one. Calling this again for the same ticket returns
        the same case.
        """
        with store_errors(not_found="Check the ticket_id: it is the number of the ticket."):
            ticket = await store(ctx).get_ticket(ticket_id)
        case, new = await cases(ctx).open(ticket.id, as_of=ticket.created_at.astimezone(UTC).date())
        return opened(case, ticket, new=new)
