"""What every tool shares while the server runs: the store client, and the open cases.

The lifespan opens the store client when the server starts and closes it when the server
stops. A tool reaches it as `ctx.request_context.lifespan_context.store`; `store(ctx)` is the
short form. `cases(ctx)` is the server's `CaseBook`, and `require_case(ctx, case_id)` is how a
write tool gets its case (or refuses the call).
"""

from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, TypeAlias

from mcp.server.mcpserver import Context, MCPServer

from mcp_server.cases import Case, CaseBook
from mcp_server.store_client import StoreClient


@dataclass(frozen=True)
class AppContext:
    store: StoreClient
    cases: CaseBook = field(default_factory=CaseBook)


# A plain alias, not a `type` statement: the SDK finds a tool's Context parameter by its
# annotation, and a TypeAliasType would hide it (ctx would become a tool argument).
ToolContext: TypeAlias = Context[AppContext, Any]  # noqa: UP040

type StoreFactory = Callable[[], StoreClient]
"""Makes the store client. `main` passes one built from the settings; tests pass a fake."""


def lifespan_for(make_store: StoreFactory):
    """A lifespan that opens the store client at startup and closes it at shutdown."""

    @asynccontextmanager
    async def lifespan(server: MCPServer[AppContext]) -> AsyncGenerator[AppContext]:
        async with make_store() as store:
            yield AppContext(store=store)

    return lifespan


def store(ctx: ToolContext) -> StoreClient:
    return ctx.request_context.lifespan_context.store


def cases(ctx: ToolContext) -> CaseBook:
    return ctx.request_context.lifespan_context.cases


def require_case(ctx: ToolContext, case_id: str) -> Case:
    """The case `open_case` issued under `case_id`; any other id is refused before the store
    is called."""
    return cases(ctx).require(case_id)
