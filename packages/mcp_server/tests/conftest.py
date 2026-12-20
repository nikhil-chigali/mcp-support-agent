"""Shared fixtures for the MCP server tests: settings, a store faked at the transport, and
the case store's test database.

`FakeStore` stands in for the network (`httpx2.MockTransport`): each request is recorded, and
answered by the next queued reply, or by a valid sample body for its path. No test here
talks to a real store or imports `store`.

Tool tests keep cases in memory (`memory_cases`). Tests of the Postgres case book use
`cases_test_url`: `cases_test`, migrated to head and emptied before each test. Without
Postgres they skip; CI sets `MCP_REQUIRE_DB=1`, which turns that skip into a failure.
"""

import json
import os
import re
import subprocess
import sys
from collections import deque
from collections.abc import AsyncGenerator, Callable, Generator
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp.client import Client
from mcp.types import CallToolResult
from sqlalchemy import create_engine
from sqlalchemy import text as sql
from sqlalchemy.exc import OperationalError

from mcp_server.context import memory_cases
from mcp_server.server import build_server
from mcp_server.settings import Settings
from mcp_server.store_client import StoreClient

TEST_KEY = "test-mcp-server-key-0123"

CUSTOMER = {
    "id": 7,
    "name": "Jane Doe",
    "email": "jane@example.com",
    "created_at": "2025-01-02T03:04:05Z",
}
ITEM_SUMMARY = {"order_item_id": 31, "sku": "KTL-01", "name": "Kettle", "qty": 1}
ORDER_SUMMARY = {
    "id": 12,
    "customer_id": 7,
    "status": "delivered",
    "placed_at": "2026-05-01T10:00:00Z",
    "shipped_at": "2026-05-02T10:00:00Z",
    "delivered_at": "2026-05-05T10:00:00Z",
    "expected_by": "2026-05-06",
    "cancelled_at": None,
    "total_cents": 4999,
    "refunded_cents": 0,
    "items": [ITEM_SUMMARY],
}
ORDER_ITEM = {
    "id": 31,
    "sku": "KTL-01",
    "name": "Kettle",
    "qty": 1,
    "unit_price_cents": 4999,
    "paid_cents": 4999,
    "refunded_cents": 0,
    "remaining_cents": 4999,
}
ORDER_DETAIL = {
    **ORDER_SUMMARY,
    "items": [ORDER_ITEM],
    "refunds": [],
    "returns": [],
    "replacements": [],
}
ELIGIBILITY = {
    "order_item_id": 31,
    "reason": "damaged",
    "as_of": "2026-06-01",
    "eligible": True,
    "rule": "R2",
    "remedies": ["refund", "replacement"],
    "method": "original_payment",
    "paid_cents": 4999,
    "already_refunded_cents": 0,
    "restocking_fee_cents": 0,
    "max_refund_cents": 4999,
    "return_required": False,
    "requires_manager_approval": False,
    "explanation": "Damaged on arrival, within 30 days.",
}

REFUND_RECORD = {
    "id": 88,
    "order_id": 12,
    "order_item_id": 31,
    "amount_cents": 4999,
    "method": "original_payment",
    "reason": "damaged",
    "rule": "R2",
    "approved_by": None,
    "created_at": "2026-06-01T12:00:00Z",
}
REFUND_OUT = {
    "refund_id": 88,
    "order_item_id": 31,
    "amount_cents": 4999,
    "method": "original_payment",
    "rule": "R2",
    "approved_by": None,
    "return": {"return_id": 5, "status": "awaiting"},
    "item_refunded_total_cents": 4999,
}
CANCEL_OUT = {
    "order": {**ORDER_DETAIL, "status": "cancelled", "refunds": [REFUND_RECORD]},
    "refunds": [REFUND_RECORD],
    "total_refunded_cents": 4999,
}
REPLACEMENT_OUT = {
    "replacement_id": 9,
    "order_item_id": 31,
    "status": "created",
    "rule": "R2",
    "return": None,
}
TICKET_MESSAGE = {
    "id": 301,
    "author": "agent",
    "body": "Your refund is on its way.",
    "created_at": "2026-06-01T12:00:00Z",
}
TICKET_DETAIL = {
    "id": 40,
    "customer_email": "jane@example.com",
    "subject": "Broken kettle",
    "body": "It arrived cracked.",
    "status": "escalated",
    "created_at": "2026-05-31T09:00:00Z",
    "resolved_at": None,
    "escalation": {
        "reason": "Customer disputes the policy.",
        "summary": "Refund refused under R6; customer insists.",
        "escalated_at": "2026-06-01T12:00:00Z",
    },
    "messages": [TICKET_MESSAGE],
}
TICKET_OPEN = {**TICKET_DETAIL, "status": "open", "escalation": None, "messages": []}

SAMPLES: dict[str, Any] = {
    r"/v1/customers": {"customers": [CUSTOMER]},
    r"/v1/customers/\d+": CUSTOMER,
    r"/v1/customers/\d+/history": {
        "customer": CUSTOMER,
        "orders": [ORDER_SUMMARY],
        "refunds": [],
        "tickets": [],
    },
    r"/v1/orders": {"orders": [ORDER_SUMMARY]},
    r"/v1/orders/\d+": ORDER_DETAIL,
    r"/v1/order-items/\d+/eligibility": ELIGIBILITY,
    r"/v1/policy/refunds": {"markdown": "# Refunds\n"},
    r"/v1/refunds": REFUND_OUT,
    r"/v1/orders/\d+/cancel": CANCEL_OUT,
    r"/v1/replacements": REPLACEMENT_OUT,
    r"/v1/tickets/\d+": TICKET_OPEN,
    r"/v1/tickets/\d+/messages": TICKET_MESSAGE,
    r"/v1/tickets/\d+/escalate": TICKET_DETAIL,
}


def sample_for(path: str) -> Any:
    for pattern, body in SAMPLES.items():
        if re.fullmatch(pattern, path):
            return body
    raise AssertionError(f"no sample body for {path}")


def envelope(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details}}


type Reply = httpx2.Response | Exception


class FakeStore:
    """A store at the transport level. Queue replies with `then`; the rest get a sample body."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.replies: deque[Reply] = deque()
        self.waits: list[float] = []

    def then(self, *replies: Reply) -> FakeStore:
        self.replies.extend(replies)
        return self

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if self.replies:
            reply = self.replies.popleft()
            if isinstance(reply, Exception):
                raise reply
            return reply
        return httpx2.Response(200, json=sample_for(request.url.path))

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)

    def client(self, settings: Settings) -> StoreClient:
        return StoreClient(settings, transport=httpx2.MockTransport(self.handle), sleep=self.sleep)


def json_reply(status: int, body: Any, headers: dict[str, str] | None = None) -> httpx2.Response:
    return httpx2.Response(status, content=json.dumps(body).encode(), headers=headers)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("MCP_STORE_URL", "http://store.test")
    monkeypatch.setenv("MCP_STORE_API_KEY", TEST_KEY)
    return Settings()  # pyright: ignore[reportCallIssue]


@pytest.fixture
def store() -> FakeStore:
    return FakeStore()


@pytest.fixture
def make_client(store: FakeStore, settings: Settings) -> Callable[[], StoreClient]:
    return lambda: store.client(settings)


@pytest.fixture
async def client(store: FakeStore, settings: Settings) -> AsyncGenerator[Client]:
    """A real MCP client on the server, in memory (2026-07-28), over the fake store.

    `Client(server)` runs the whole protocol in process: tool listing, argument validation,
    structured results and isError, exactly as a host would see them.
    """
    async with Client(build_server(lambda: store.client(settings), memory_cases)) as client:
        yield client


TICKET_FILED_ON = "2026-05-31"
"""The sample ticket's `created_at` as a date: the `as_of` a case opened on it records."""


@pytest.fixture
async def case_id(client: Client, store: FakeStore) -> str:
    """A case opened on the sample ticket (40). Its store request is then forgotten, so a test
    sees only the requests of the tools it calls."""
    result = await client.call_tool("open_case", {"ticket_id": 40})
    assert result.structured_content is not None, text(result)
    store.requests.clear()
    return result.structured_content["case_id"]


def text(result: CallToolResult) -> str:
    """A tool result's text rendering: what a host that ignores structure shows the model."""
    return " ".join(getattr(block, "text", "") for block in result.content)


# ---- the case store's test database -----------------------------------------------------------

CASES_TEST_URL = os.environ.get(
    "MCP_TEST_CASES_DATABASE_URL",
    "postgresql+psycopg://cases_app:cases_app@localhost:5432/cases_test",
)
MCP_SERVER_PACKAGE = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def migrated_cases_test() -> str:
    """`cases_test`, migrated to head; skipped without Postgres unless MCP_REQUIRE_DB is set."""
    engine = create_engine(CASES_TEST_URL)
    try:
        with engine.connect():
            pass
    except OperationalError:
        if os.environ.get("MCP_REQUIRE_DB"):
            raise
        pytest.skip("cases_test is not reachable; run `just up`")
    finally:
        engine.dispose()
    # A subprocess, because alembic's env.py reads MCP_CASES_DATABASE_URL at import.
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=MCP_SERVER_PACKAGE,
        env={**os.environ, "MCP_CASES_DATABASE_URL": CASES_TEST_URL},
        check=True,
        capture_output=True,
    )
    return CASES_TEST_URL


@pytest.fixture
def cases_test_url(migrated_cases_test: str) -> Generator[str]:
    """The URL of an empty, migrated `cases_test`: each test starts with no cases."""
    engine = create_engine(migrated_cases_test)
    with engine.begin() as conn:
        conn.execute(sql("TRUNCATE cases, tool_calls"))
    engine.dispose()
    yield migrated_cases_test
