"""What every tool shares while the server runs: the store client, opened once.

The lifespan opens it when the server starts and closes it when the server stops. A tool
reaches it as `ctx.request_context.lifespan_context.store`; `store(ctx)` is the short form.
"""

from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, TypeAlias

from mcp.server.mcpserver import Context, MCPServer

from mcp_server.store_client import StoreClient


@dataclass(frozen=True)
class AppContext:
    store: StoreClient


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
