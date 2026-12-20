"""`find_customer`: who a ticket is about.

Tickets carry no customer id on purpose: resolving who wrote in is the agent's job. An email
search is exact (case-insensitive) and finds at most one person; a name search is partial and
can find several (the seed has three Janes).

Emails are masked in name-search results (decided Dec 13, #27), so the emails of customers
who didn't write in never reach the model. An email search shows the email in full: the
model sent it, so masking it would hide nothing.

It takes the case (`case_id`), like every tool after `open_case` (settled Dec 20, #52).
"""

from datetime import datetime
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from mcp_server.cases import CaseId
from mcp_server.context import ToolContext, require_case, store
from mcp_server.errors import store_errors
from mcp_server.store_models import Customer


class CustomerMatch(BaseModel):
    customer_id: int
    name: str
    email: str = Field(description="Masked (j***@example.com) when the search was by name.")
    customer_since: datetime


class FoundCustomers(BaseModel):
    matches: list[CustomerMatch] = Field(description="Every match; empty when none.")
    summary: str = Field(description="What the search found and what to do next.")


def mask_email(email: str) -> str:
    """Keep the first letter of the local part and the whole domain: j***@example.com."""
    local, at, domain = email.partition("@")
    if not at:
        return "***"
    return f"{local[:1]}***@{domain}"


def found(customers: list[Customer], *, by: str, masked: bool) -> FoundCustomers:
    matches = [
        CustomerMatch(
            customer_id=c.id,
            name=c.name,
            email=mask_email(c.email) if masked else c.email,
            customer_since=c.created_at,
        )
        for c in customers
    ]
    if not matches:
        summary = f"No customer matches that {by}. Ask the customer for the email on their account."
    elif len(matches) == 1:
        summary = f"One customer matches that {by}: customer_id {matches[0].customer_id}."
    else:
        summary = (
            f"{len(matches)} customers match that {by}. Don't guess: ask the customer to "
            "confirm which account is theirs (the masked emails can help them)."
        )
    return FoundCustomers(matches=matches, summary=summary)


def register(server: MCPServer) -> None:
    @server.tool(
        title="Find customer",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def find_customer(
        ctx: ToolContext,
        case_id: CaseId,
        email: Annotated[
            str | None,
            Field(description="The account email; exact match, case-insensitive."),
        ] = None,
        name: Annotated[
            str | None,
            Field(
                min_length=2,  # as the store's spec: a shorter name is refused there too
                description="Part of the customer's name; may match several people.",
            ),
        ] = None,
    ) -> FoundCustomers:
        """Find the customer a ticket is about: the first step after open_case.

        Search by email whenever the ticket has one: it finds exactly the right account.
        Search by name only when there is no email. A name can match several people, whose
        emails come back masked; then ask the customer which account is theirs rather than
        picking one. Send exactly one of email or name.

        Returns customer_id, which the order tools take.
        """
        await require_case(ctx, case_id)
        if (email is None) == (name is None):
            raise ToolError("Send exactly one of email or name.")
        with store_errors():
            customers = await store(ctx).find_customers(email=email, name=name)
        if email is not None:
            return found(customers, by="email", masked=False)
        return found(customers, by="name", masked=True)
