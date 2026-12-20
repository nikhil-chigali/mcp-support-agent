"""`open_case` and `require_case`, through the whole protocol in memory.

What matters: the case id comes from the server (never the model), one ticket gets one case,
and a write tool refuses a case id this server didn't issue before calling the store.
"""

import re
from typing import Any

import pytest
from mcp.client import Client

from mcp_server.context import ToolContext, memory_cases, require_case
from mcp_server.context import store as store_client
from mcp_server.server import build_server
from mcp_server.store_models import EscalateRequest

from .conftest import TICKET_DETAIL, TICKET_OPEN, FakeStore, Settings, envelope, json_reply, text

pytestmark = pytest.mark.anyio

CASE_ID = re.compile(r"case_[0-9a-f]{16}")


async def open_case(client: Client, ticket_id: int = 40) -> dict[str, Any]:
    result = await client.call_tool("open_case", {"ticket_id": ticket_id})
    assert result.is_error is False, text(result)
    assert result.structured_content is not None
    return result.structured_content


# ---- what a host sees ------------------------------------------------------------------------


async def test_open_case_takes_only_a_ticket_id(client: Client) -> None:
    [tool] = [t for t in (await client.list_tools()).tools if t.name == "open_case"]

    assert set(tool.input_schema["properties"]) == {"ticket_id"}  # no case_id from the model
    assert tool.input_schema["required"] == ["ticket_id"]
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is False
    assert tool.annotations.destructive_hint is False
    assert tool.annotations.idempotent_hint is True


# ---- opening a case ----------------------------------------------------------------------------


async def test_a_new_case_has_a_server_issued_id_and_the_ticket(
    client: Client, store: FakeStore
) -> None:
    opened = await open_case(client)

    assert CASE_ID.fullmatch(opened["case_id"])
    assert opened["ticket_id"] == 40
    assert opened["already_open"] is False
    assert opened["status"] == "open"
    assert opened["customer_email"] == "jane@example.com"
    assert (opened["subject"], opened["body"]) == ("Broken kettle", "It arrived cracked.")
    assert "find_customer" in opened["summary"]
    [request] = store.requests
    assert (request.method, request.url.path) == ("GET", "/v1/tickets/40")


async def test_the_same_ticket_gets_the_same_case(client: Client, store: FakeStore) -> None:
    store.then(
        json_reply(200, TICKET_OPEN),
        json_reply(200, TICKET_OPEN),
        json_reply(200, {**TICKET_OPEN, "id": 41}),
    )
    first = await open_case(client, 40)
    again = await open_case(client, 40)
    other = await open_case(client, 41)

    assert again["case_id"] == first["case_id"]
    assert again["already_open"] is True
    assert "Don't open another case" in again["summary"]
    assert other["case_id"] != first["case_id"]


async def test_case_ids_are_not_predictable(store: FakeStore, settings: Settings) -> None:
    """Ids are random: two empty case books give the same ticket different ids."""
    ids = set()
    for _ in range(2):
        async with Client(build_server(lambda: store.client(settings), memory_cases)) as client:
            ids.add((await open_case(client))["case_id"])

    assert len(ids) == 2


async def test_a_finished_ticket_says_so(client: Client, store: FakeStore) -> None:
    store.then(json_reply(200, TICKET_DETAIL))  # escalated

    opened = await open_case(client)

    assert opened["status"] == "escalated"
    assert "already escalated" in opened["summary"]


async def test_an_unknown_ticket_is_a_readable_error(client: Client, store: FakeStore) -> None:
    store.then(json_reply(404, envelope("not_found", "Ticket 999 not found.", ticket_id=999)))

    result = await client.call_tool("open_case", {"ticket_id": 999})

    assert result.is_error is True
    assert "Ticket 999 not found." in text(result)
    assert "Check the ticket_id" in text(result)


# ---- require_case: how the write tools will get their case -----------------------------------


@pytest.fixture
async def probe(store: FakeStore, settings: Settings):
    """The server plus a stand-in write tool that does what #39–#41's tools will do."""
    server = build_server(lambda: store.client(settings), memory_cases)

    @server.tool()
    async def probe_write(ctx: ToolContext, case_id: str) -> str:
        case = await require_case(ctx, case_id)
        await store_client(ctx).escalate_ticket(
            case.ticket_id, EscalateRequest(reason="r", summary="s"), case_id=case.case_id
        )
        return case.case_id

    async with Client(server) as client:
        yield client


async def test_a_made_up_case_id_is_refused_before_the_store(
    probe: Client, store: FakeStore
) -> None:
    result = await probe.call_tool("probe_write", {"case_id": "case_0000000000000000"})

    assert result.is_error is True
    assert "open_case" in text(result)
    assert store.requests == []


async def test_an_issued_case_id_reaches_the_store(probe: Client, store: FakeStore) -> None:
    case_id = (await open_case(probe))["case_id"]

    result = await probe.call_tool("probe_write", {"case_id": case_id})

    assert result.is_error is False, text(result)
    write = store.requests[-1]
    assert (write.method, write.url.path) == ("POST", "/v1/tickets/40/escalate")
    assert write.headers["X-Case-Id"] == case_id
