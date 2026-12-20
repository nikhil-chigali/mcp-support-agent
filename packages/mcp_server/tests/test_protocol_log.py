"""The server logs the protocol version a client ends up speaking, once, in either era."""

import logging

import pytest
from mcp.client import Client
from mcp.types import Implementation

from mcp_server.context import memory_cases
from mcp_server.server import build_server

from .conftest import FakeStore, Settings

pytestmark = pytest.mark.anyio

LOGGER = "mcp_server.protocol_log"


def protocol_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.INFO
    ]


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("auto", "MCP protocol 2026-07-28 (no handshake: the version comes with each request)"),
        ("legacy", "MCP protocol 2025-11-25 (initialize: test-host 9.9 asked for 2025-11-25)"),
    ],
)
async def test_the_agreed_version_is_logged_once(
    mode: str, expected: str, store: FakeStore, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    async with Client(
        build_server(lambda: store.client(settings), memory_cases),
        mode=mode,
        client_info=Implementation(name="test-host", version="9.9"),
    ) as client:
        await client.list_tools()
        await client.list_tools()

    assert protocol_lines(caplog) == [expected]
