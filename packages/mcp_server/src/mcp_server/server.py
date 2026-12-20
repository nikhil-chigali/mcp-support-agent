"""The Hearth & Kettle support MCP server (official `mcp` SDK, protocol 2026-07-28).

`build_server` wires the tools to a store client and a case book. `main` builds both from the
`MCP_*` settings, checks the case store is reachable and migrated, and serves over stdio.
stdout carries the protocol, so nothing else may print there: logs go to stderr.
"""

import logging
import sys
from importlib.metadata import version

from mcp.server.mcpserver import MCPServer

from mcp_server.call_log import LogToolCalls
from mcp_server.case_db import CaseStoreError, check_case_store, postgres_cases
from mcp_server.context import AppContext, CasesFactory, StoreFactory, lifespan_for
from mcp_server.protocol_log import LogProtocolVersion
from mcp_server.settings import ConfigError, load_settings
from mcp_server.store_client import StoreClient
from mcp_server.tools import (
    cancellations,
    cases,
    customers,
    eligibility,
    orders,
    refunds,
    replacements,
    tickets,
)

INSTRUCTIONS = """\
Support tools for Hearth & Kettle, an online kitchenware store. Start every ticket with \
open_case, which returns the ticket and a case_id that every other tool needs. Then \
find_customer (by the ticket's email), and list_orders and get_order to find the order it is \
about. Before offering any refund or replacement, call check_refund_eligibility; then \
issue_refund or create_replacement with the case_id. An order that hasn't shipped can be \
called off whole with cancel_order. Finish with reply_to_ticket, or escalate_ticket when \
a person must decide. The store enforces the refund policy and computes every \
amount: never promise a refund the store hasn't confirmed. Amounts are integer cents \
(4999 = $49.99). A failed call ends with "Next:", what to do about it."""


def build_server(make_store: StoreFactory, make_cases: CasesFactory) -> MCPServer[AppContext]:
    server: MCPServer[AppContext] = MCPServer(
        "hearth-and-kettle-support",
        title="Hearth & Kettle support",
        version=version("mcp-server"),  # from pyproject.toml; hosts show it as serverInfo
        instructions=INSTRUCTIONS,
        lifespan=lifespan_for(make_store, make_cases),
        middleware=[LogProtocolVersion(), LogToolCalls()],
    )
    cases.register(server)
    customers.register(server)
    orders.register(server)
    eligibility.register(server)
    refunds.register(server)
    replacements.register(server)
    cancellations.register(server)
    tickets.register(server)
    return server


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    # httpx2 logs every request URL at INFO, and a customer search puts an email or a name
    # in the query string: keep customers' details out of the logs.
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    try:
        settings = load_settings()
        check_case_store(settings.cases_database_url)
    except (ConfigError, CaseStoreError) as e:
        print(e, file=sys.stderr)
        sys.exit(2)
    build_server(
        lambda: StoreClient(settings), lambda: postgres_cases(settings.cases_database_url)
    ).run("stdio")
