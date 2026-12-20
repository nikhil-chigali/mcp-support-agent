"""Cases: the server's record of working on one ticket.

Every store write needs a case id (`X-Case-Id`), and the idempotency keys of the write tools
are derived from it. So the case id must come from the server, never from the model (settled
Dec 15, #38): `open_case` issues it, and the write tools refuse any case id this server
didn't issue (`require`).

One case per ticket: opening a ticket that already has a case returns that case. Two cases for
one ticket would give the same refund two different keys, and the store would refund twice.

A case also records `as_of`, the date the ticket was filed: the store judges every refund
and replacement as of that day, never its own today (#52). The model never supplies it.

A `CaseBook` keeps the cases, and the log of every tool call made under each (`record_call`,
written by the `LogToolCalls` middleware). The server uses `PostgresCaseBook` (`case_db.py`),
so cases outlive a restart and every server process sees the same ones (settled Dec 20, #51).
The fast tool tests use `MemoryCaseBook`; one shared test suite runs against both, so they
behave the same.
"""

import hashlib
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Annotated, Any, Protocol

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

CASE_ID_PREFIX = "case_"


def new_case_id() -> str:
    """`case_` + 16 random hex digits: unguessable, and well inside the store's 200-char limit."""
    return CASE_ID_PREFIX + secrets.token_hex(8)


CaseId = Annotated[
    str, Field(min_length=1, description="The case_id open_case returned for the ticket.")
]
"""The `case_id` argument of every tool after `open_case`."""


@dataclass(frozen=True)
class Case:
    case_id: str
    ticket_id: int
    as_of: date
    """When the ticket was filed (UTC date): the day the store judges the case's requests."""


@dataclass(frozen=True)
class ToolCall:
    """One tool call made under a case, as the log keeps it."""

    tool: str
    arguments: Mapping[str, Any]
    error: str | None
    """The error text the model read, or None when the call succeeded."""


class CaseBook(Protocol):
    """Where the server keeps its cases and the calls made under them."""

    async def open(self, ticket_id: int, as_of: date) -> tuple[Case, bool]:
        """The ticket's case, and whether it is new (False: it was already open, and keeps
        the `as_of` it was opened with)."""
        ...

    async def get(self, case_id: str) -> Case | None:
        """The case issued under `case_id`, or None if this server never issued it."""
        ...

    async def record_call(self, case_id: str, call: ToolCall) -> None:
        """Add one call to the case's log. The case must exist."""
        ...

    async def calls(self, case_id: str) -> list[ToolCall]:
        """The case's calls, oldest first."""
        ...


async def require(book: CaseBook, case_id: str) -> Case:
    """The case issued under `case_id`, or a `ToolError` the model can act on."""
    if (case := await book.get(case_id)) is None:
        raise ToolError(
            f"No open case has case_id {case_id!r}. Call open_case with the ticket's id "
            "and use the case_id it returns; never make one up."
        )
    return case


@dataclass
class MemoryCaseBook:
    """Cases in this process's memory: for tests that don't need Postgres."""

    _by_id: dict[str, Case] = field(default_factory=dict)
    _by_ticket: dict[int, Case] = field(default_factory=dict)
    _calls: dict[str, list[ToolCall]] = field(default_factory=dict)

    async def open(self, ticket_id: int, as_of: date) -> tuple[Case, bool]:
        if (case := self._by_ticket.get(ticket_id)) is not None:
            return case, False
        case = Case(case_id=new_case_id(), ticket_id=ticket_id, as_of=as_of)
        self._by_id[case.case_id] = case
        self._by_ticket[ticket_id] = case
        return case, True

    async def get(self, case_id: str) -> Case | None:
        return self._by_id.get(case_id)

    async def record_call(self, case_id: str, call: ToolCall) -> None:
        if case_id not in self._by_id:
            raise KeyError(f"no case {case_id!r}")  # Postgres refuses it by foreign key
        self._calls.setdefault(case_id, []).append(call)

    async def calls(self, case_id: str) -> list[ToolCall]:
        return list(self._calls.get(case_id, []))


KEY_SEPARATOR = "\x1f"  # ASCII unit separator: can't appear in a case id or a number


def idempotency_key(case: Case, tool: str, *parts: int | str) -> str:
    """The `Idempotency-Key` for one write: the same case, tool and parts give the same key.

    The model never sees or sets it. Repeating a write with the same arguments in the same
    case sends the same key, so the store replays its first answer instead of acting twice.
    A different case, or a different amount, is a different key: a new attempt that the store
    judges on its own. The separator keeps ("1", "23") and ("12", "3") apart. Hex SHA-256 is
    64 characters, well inside the store's 200.
    """
    material = KEY_SEPARATOR.join([case.case_id, tool, *(str(p) for p in parts)])
    return hashlib.sha256(material.encode()).hexdigest()
