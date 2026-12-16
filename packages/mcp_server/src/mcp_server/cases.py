"""Cases: the server's record of working on one ticket (minimal, in memory, until Phase 4).

Every store write needs a case id (`X-Case-Id`), and the idempotency keys of the write tools
are derived from it. So the case id must come from the server, never from the model (settled
Dec 15, #38): `open_case` issues it, and the write tools refuse any case id this server
didn't issue (`require_case`).

One case per ticket: opening a ticket that already has a case returns that case. Two cases for
one ticket would give the same refund two different keys, and the store would refund twice.

Cases live in this process's memory: a restart forgets them, and a second server process
(Claude Desktop starts one per connection) has its own. Phase 4 moves them into the `cases`
database, without changing what the tools see.
"""

import secrets
from dataclasses import dataclass, field

from mcp.server.mcpserver.exceptions import ToolError

CASE_ID_PREFIX = "case_"


def new_case_id() -> str:
    """`case_` + 16 random hex digits: unguessable, and well inside the store's 200-char limit."""
    return CASE_ID_PREFIX + secrets.token_hex(8)


@dataclass(frozen=True)
class Case:
    case_id: str
    ticket_id: int


@dataclass
class CaseBook:
    """The cases this server process has opened, by case id and by ticket."""

    _by_id: dict[str, Case] = field(default_factory=dict)
    _by_ticket: dict[int, Case] = field(default_factory=dict)

    def open(self, ticket_id: int) -> tuple[Case, bool]:
        """The ticket's case, and whether it is new (False: it was already open)."""
        if (case := self._by_ticket.get(ticket_id)) is not None:
            return case, False
        case = Case(case_id=new_case_id(), ticket_id=ticket_id)
        self._by_id[case.case_id] = case
        self._by_ticket[ticket_id] = case
        return case, True

    def require(self, case_id: str) -> Case:
        """The case this server issued under `case_id`, or a `ToolError` the model can act on."""
        if (case := self._by_id.get(case_id)) is None:
            raise ToolError(
                f"No open case has case_id {case_id!r}. Call open_case with the ticket's id "
                "and use the case_id it returns; never make one up."
            )
        return case
