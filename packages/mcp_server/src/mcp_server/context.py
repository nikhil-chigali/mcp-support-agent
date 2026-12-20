"""What every tool shares while the server runs: the store client, and the case book.

The lifespan opens both when the server starts and closes them when it stops. A tool reaches
the store as `ctx.request_context.lifespan_context.store`; `store(ctx)` is the short form.
`cases(ctx)` is the server's `CaseBook`, and `await require_case(ctx, case_id)` is how a
write tool gets its case (or refuses the call).
"""

from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Any, TypeAlias

from mcp.server.mcpserver import Context, MCPServer

from mcp_server.cases import Case, CaseBook, MemoryCaseBook, require
from mcp_server.store_client import StoreClient


@dataclass(frozen=True)
class AppContext:
    store: StoreClient
    cases: CaseBook


# A plain alias, not a `type` statement: the SDK finds a tool's Context parameter by its
# annotation, and a TypeAliasType would hide it (ctx would become a tool argument).
ToolContext: TypeAlias = Context[AppContext, Any]  # noqa: UP040

type StoreFactory = Callable[[], StoreClient]
"""Makes the store client. `main` passes one built from the settings; tests pass a fake."""

type CasesFactory = Callable[[], AbstractAsyncContextManager[CaseBook]]
"""Opens the case book for the server's life. `main` passes `postgres_cases`; the tool tests
pass `memory_cases`."""


@asynccontextmanager
async def memory_cases() -> AsyncGenerator[CaseBook]:
    yield MemoryCaseBook()


def lifespan_for(make_store: StoreFactory, make_cases: CasesFactory):
    """A lifespan that opens the store client and the case book at startup, and closes them
    at shutdown."""

    @asynccontextmanager
    async def lifespan(server: MCPServer[AppContext]) -> AsyncGenerator[AppContext]:
        async with make_store() as store, make_cases() as case_book:
            yield AppContext(store=store, cases=case_book)

    return lifespan


def store(ctx: ToolContext) -> StoreClient:
    return ctx.request_context.lifespan_context.store


def cases(ctx: ToolContext) -> CaseBook:
    return ctx.request_context.lifespan_context.cases


async def require_case(ctx: ToolContext, case_id: str) -> Case:
    """The case `open_case` issued under `case_id`; any other id is refused before the store
    is called."""
    return await require(cases(ctx), case_id)
