"""Log every tool call against its case (#52).

One server middleware sees every `tools/call`, so no tool can forget to log. A call is logged
when it names a case this server issued: the `case_id` argument, or for `open_case` the case
its result returns. A call with an unknown or made-up `case_id` is refused by the tool and has
no case to be logged against, so it isn't.

Each row keeps the tool, its arguments, and the error text the model read (None when it
worked). The log is a record, never a gate: if writing it fails, the failure goes to stderr
and the tool's answer reaches the model unchanged.
"""

import logging
from collections.abc import Mapping
from typing import Any

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from pydantic import BaseModel

from mcp_server.cases import ToolCall

logger = logging.getLogger(__name__)

TOOLS_CALL = "tools/call"


def as_mapping(result: object) -> Mapping[str, Any]:
    """A `tools/call` result as the JSON the client receives."""
    if isinstance(result, BaseModel):
        return result.model_dump(by_alias=True, exclude_none=True)
    return result if isinstance(result, Mapping) else {}


def error_text(result: Mapping[str, Any]) -> str | None:
    if not result.get("isError"):
        return None
    return " ".join(
        str(block.get("text", "")) for block in result.get("content", []) if isinstance(block, dict)
    )


class LogToolCalls:
    """Server middleware: record each tool call that names a case in the case book."""

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        result = await call_next(ctx)
        if ctx.method == TOOLS_CALL:
            try:
                await self._record(ctx, as_mapping(result))
            except Exception:  # the log must never change the tool's answer
                logger.warning("couldn't log a tool call", exc_info=True)
        return result

    async def _record(self, ctx: ServerRequestContext[Any, Any], result: Mapping[str, Any]) -> None:
        params = ctx.params or {}
        arguments = dict(params.get("arguments") or {})
        opened = result.get("structuredContent") or {}
        case_id = arguments.get("case_id") or opened.get("case_id")
        if not isinstance(case_id, str):
            return
        book = ctx.lifespan_context.cases
        if await book.get(case_id) is None:
            return  # not a case this server issued: the tool refused it
        call = ToolCall(tool=str(params.get("name")), arguments=arguments, error=error_text(result))
        await book.record_call(case_id, call)
