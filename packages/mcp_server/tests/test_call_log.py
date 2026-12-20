"""The call log and the case's as_of, through the whole protocol in memory.

Every tool call that names a case this server issued leaves one row, made by one middleware
(`LogToolCalls`), so no tool can forget. The case records the day its ticket was filed, and
the server, never the model, sends it to the store.
"""

from collections.abc import AsyncGenerator
from contextlib import nullcontext
from datetime import date
from typing import Any

import pytest
from mcp.client import Client

from mcp_server.cases import MemoryCaseBook, ToolCall
from mcp_server.server import build_server
from mcp_server.settings import Settings

from .conftest import TICKET_OPEN, FakeStore, envelope, json_reply, text

pytestmark = pytest.mark.anyio

READ_CALLS: list[tuple[str, dict[str, Any]]] = [
    ("find_customer", {"email": "jane@example.com"}),
    ("list_orders", {"customer_id": 7}),
    ("get_order", {"order_id": 12}),
    ("check_refund_eligibility", {"order_item_id": 31, "reason": "damaged"}),
]


@pytest.fixture
def book() -> MemoryCaseBook:
    return MemoryCaseBook()


@pytest.fixture
async def logged(
    store: FakeStore, settings: Settings, book: MemoryCaseBook
) -> AsyncGenerator[Client]:
    """A client on a server whose case book the test can read."""
    server = build_server(lambda: store.client(settings), lambda: nullcontext(book))
    async with Client(server) as client:
        yield client


async def open_case(client: Client) -> str:
    result = await client.call_tool("open_case", {"ticket_id": 40})
    assert result.structured_content is not None, text(result)
    return result.structured_content["case_id"]


# ---- as_of -------------------------------------------------------------------------------------


async def test_the_case_records_the_day_the_ticket_was_filed_in_utc(
    logged: Client, store: FakeStore, book: MemoryCaseBook
) -> None:
    """Filed at 23:30 on May 31 two hours west of UTC: May 31 locally, June 1 in UTC."""
    store.then(json_reply(200, {**TICKET_OPEN, "created_at": "2026-05-31T23:30:00-02:00"}))

    case_id = await open_case(logged)

    case = await book.get(case_id)
    assert case is not None
    assert case.as_of == date(2026, 6, 1)


async def test_eligibility_is_judged_as_of_the_case_not_the_store_s_today(
    logged: Client, store: FakeStore
) -> None:
    store.then(json_reply(200, {**TICKET_OPEN, "created_at": "2026-05-04T10:00:00Z"}))
    case_id = await open_case(logged)

    await logged.call_tool(
        "check_refund_eligibility",
        {"case_id": case_id, "order_item_id": 31, "reason": "damaged"},
    )

    assert store.requests[-1].url.params["as_of"] == "2026-05-04"


# ---- the case on every read tool ---------------------------------------------------------------


@pytest.mark.parametrize(("tool", "arguments"), READ_CALLS, ids=[c[0] for c in READ_CALLS])
async def test_a_read_tool_refuses_a_made_up_case_before_the_store(
    logged: Client, store: FakeStore, tool: str, arguments: dict[str, Any]
) -> None:
    result = await logged.call_tool(tool, {"case_id": "case_0000000000000000", **arguments})

    assert result.is_error is True
    assert "Call open_case" in text(result)
    assert store.requests == []


# ---- the log -----------------------------------------------------------------------------------


async def test_every_call_under_a_case_is_logged_once_in_order(
    logged: Client, store: FakeStore, book: MemoryCaseBook
) -> None:
    case_id = await open_case(logged)
    for tool, arguments in READ_CALLS:
        await logged.call_tool(tool, {"case_id": case_id, **arguments})

    calls = await book.calls(case_id)

    assert [c.tool for c in calls] == ["open_case", *(tool for tool, _ in READ_CALLS)]
    assert calls[0] == ToolCall(tool="open_case", arguments={"ticket_id": 40}, error=None)
    assert calls[2].arguments == {"case_id": case_id, "customer_id": 7}
    assert all(c.error is None for c in calls)


async def test_a_failed_call_logs_the_error_the_model_read(
    logged: Client, store: FakeStore, book: MemoryCaseBook
) -> None:
    case_id = await open_case(logged)
    store.then(json_reply(404, envelope("not_found", "No order with id 99.", order_id=99)))

    result = await logged.call_tool("get_order", {"case_id": case_id, "order_id": 99})

    [_, call] = await book.calls(case_id)
    assert call.error == text(result)
    assert "No order with id 99." in (call.error or "")


async def test_bad_arguments_under_a_case_are_logged_too(
    logged: Client, book: MemoryCaseBook
) -> None:
    """Refused by the tool's schema before the store: still a call the model made."""
    case_id = await open_case(logged)

    await logged.call_tool("get_order", {"case_id": case_id, "order_id": 0})

    [_, call] = await book.calls(case_id)
    assert call.tool == "get_order"
    assert call.error is not None


async def test_a_made_up_case_logs_nothing_and_warns_nothing(
    logged: Client, book: MemoryCaseBook, caplog: pytest.LogCaptureFixture
) -> None:
    """A refused case_id is the tool's business: no row, and no log-failure noise either."""
    case_id = await open_case(logged)

    await logged.call_tool("get_order", {"case_id": "case_0000000000000000", "order_id": 12})

    assert [c.tool for c in await book.calls(case_id)] == ["open_case"]
    assert await book.calls("case_0000000000000000") == []
    assert "couldn't log" not in caplog.text


async def test_a_log_that_fails_never_changes_the_answer(
    store: FakeStore, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    class BrokenLog(MemoryCaseBook):
        async def record_call(self, case_id: str, call: ToolCall) -> None:
            raise RuntimeError("the log is down")

    server = build_server(lambda: store.client(settings), lambda: nullcontext(BrokenLog()))
    async with Client(server) as client:
        case_id = await open_case(client)
        result = await client.call_tool("get_order", {"case_id": case_id, "order_id": 12})

    assert result.is_error is False, text(result)
    assert "couldn't log a tool call" in caplog.text
