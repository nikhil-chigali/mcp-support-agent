"""Log the MCP protocol version each client ends up speaking, once, to stderr.

Hosts don't always show it: Claude Desktop logs `initialize` without its params. Two eras
reach the server differently:

- 2025-11-25 and earlier: an `initialize` handshake. The client asks for a version and the
  server's result names the one both will use.
- 2026-07-28: no handshake. Every request carries its version, so the first one tells us.
"""

import logging
from collections.abc import Mapping
from typing import Any

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext

logger = logging.getLogger(__name__)


class LogProtocolVersion:
    """Server middleware: log the protocol version once, and again only if it changes."""

    def __init__(self) -> None:
        self._logged: str | None = None

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        result = await call_next(ctx)
        if ctx.method == "initialize" and isinstance(result, Mapping):
            # Before the handshake commits, ctx.protocol_version is only a default.
            self._log(str(result.get("protocolVersion")), handshake=ctx.params or {})
        elif ctx.method != "initialize":
            self._log(ctx.protocol_version)
        return result

    def _log(self, version: str, handshake: Mapping[str, Any] | None = None) -> None:
        if version == self._logged:
            return
        self._logged = version
        if handshake is None:
            logger.info(
                "MCP protocol %s (no handshake: the version comes with each request)", version
            )
            return
        client = handshake.get("clientInfo") or {}
        logger.info(
            "MCP protocol %s (initialize: %s %s asked for %s)",
            version,
            client.get("name", "?"),
            client.get("version", "?"),
            handshake.get("protocolVersion", "?"),
        )
