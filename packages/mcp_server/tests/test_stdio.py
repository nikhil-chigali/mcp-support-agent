"""`python -m mcp_server` as a host runs it: a subprocess speaking MCP over stdio.

Listing tools needs no store, so these run without one; the case store is `cases_test`
(the server checks it at startup). The environment is built from scratch, so a shell's MCP_*
variables can't leak in.
"""

import os
import subprocess
import sys
from importlib.metadata import version

import pytest
from mcp import StdioServerParameters
from mcp.client import Client

from .conftest import TEST_KEY

BASE_ENV = {"PATH": os.environ.get("PATH", "")}


@pytest.mark.anyio
async def test_the_server_starts_on_stdio_and_lists_its_tools(cases_test_url: str) -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcp_server"],
        env={
            **BASE_ENV,
            "MCP_STORE_API_KEY": TEST_KEY,
            "MCP_STORE_URL": "http://store.test",
            "MCP_CASES_DATABASE_URL": cases_test_url,
        },
    )
    async with Client(params) as client:
        tools = (await client.list_tools()).tools
        info, protocol = client.server_info, client.protocol_version

    assert protocol == "2026-07-28"
    assert info is not None
    assert (info.name, info.version) == ("hearth-and-kettle-support", version("mcp-server"))
    assert [t.name for t in tools] == [
        "open_case",
        "find_customer",
        "list_orders",
        "get_order",
        "check_refund_eligibility",
        "issue_refund",
        "create_replacement",
        "cancel_order",
        "reply_to_ticket",
        "escalate_ticket",
    ]


def test_without_a_key_it_stops_at_once_and_says_why() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "mcp_server"],
        env=BASE_ENV,
        capture_output=True,
        text=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
    )

    assert done.returncode == 2
    assert "MCP_STORE_API_KEY: Field required" in done.stderr
    assert done.stdout == ""  # stdout belongs to the protocol


def test_without_its_case_store_it_stops_at_once_and_says_why() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "mcp_server"],
        env={
            **BASE_ENV,
            "MCP_STORE_API_KEY": TEST_KEY,
            "MCP_CASES_DATABASE_URL": "postgresql+psycopg://cases_app:hunter2-secret@127.0.0.1:1/cases",
        },
        capture_output=True,
        text=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
    )

    assert done.returncode == 2
    assert "Can't reach the case store at" in done.stderr
    assert "hunter2" not in done.stderr
    assert done.stdout == ""
