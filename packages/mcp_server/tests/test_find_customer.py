"""find_customer through a real MCP client, in memory, over a store faked at the transport.

`Client(server)` runs the whole protocol (2026-07-28) in process: tool listing, argument
validation, structured results and isError, exactly as a host would see them.
"""

from collections.abc import AsyncGenerator
from typing import Any

import httpx2
import pytest
from mcp.client import Client
from mcp.types import CallToolResult

from mcp_server.server import build_server
from mcp_server.settings import Settings
from mcp_server.tools.customers import mask_email

from .conftest import CUSTOMER, FakeStore, envelope, json_reply

pytestmark = pytest.mark.anyio

JANES = [
    {**CUSTOMER, "id": 20, "name": "Jane Lindqvist", "email": "jane.lindqvist@example.net"},
    {**CUSTOMER, "id": 21, "name": "Jane Moreno", "email": "jmoreno@example.org"},
    {**CUSTOMER, "id": 19, "name": "Jane Okafor", "email": "jane.okafor@example.com"},
]


@pytest.fixture
async def client(store: FakeStore, settings: Settings) -> AsyncGenerator[Client]:
    async with Client(build_server(lambda: store.client(settings))) as client:
        yield client


def text(result: CallToolResult) -> str:
    return " ".join(getattr(block, "text", "") for block in result.content)


async def find(client: Client, **arguments: Any) -> CallToolResult:
    return await client.call_tool("find_customer", arguments)


# ---- what a host sees ------------------------------------------------------------------------


async def test_the_tool_is_listed_read_only_with_its_schemas(client: Client) -> None:
    [tool] = (await client.list_tools()).tools

    assert tool.name == "find_customer"
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is True
    assert tool.annotations.open_world_hint is False
    assert set(tool.input_schema["properties"]) == {"email", "name"}  # no ctx
    assert tool.output_schema is not None
    assert set(tool.output_schema["properties"]) == {"matches", "summary"}
    assert tool.description and "Search by email whenever the ticket has one" in tool.description


# ---- results ---------------------------------------------------------------------------------


async def test_a_name_search_masks_every_email(client: Client, store: FakeStore) -> None:
    store.then(json_reply(200, {"customers": JANES}))

    result = await find(client, name="Jane")

    assert not result.is_error
    assert result.structured_content is not None
    matches = result.structured_content["matches"]
    assert [m["customer_id"] for m in matches] == [20, 21, 19]
    assert [m["email"] for m in matches] == [
        "j***@example.net",
        "j***@example.org",
        "j***@example.com",
    ]
    assert result.structured_content["summary"].startswith("3 customers match that name")
    for jane in JANES:  # the text rendering leaks nothing either
        assert jane["email"] not in text(result)
    assert dict(store.requests[0].url.params) == {"name": "Jane"}


async def test_an_email_search_shows_the_email(client: Client, store: FakeStore) -> None:
    result = await find(client, email="JANE@example.com")

    assert not result.is_error
    assert result.structured_content == {
        "matches": [
            {
                "customer_id": CUSTOMER["id"],
                "name": CUSTOMER["name"],
                "email": CUSTOMER["email"],
                "customer_since": "2025-01-02T03:04:05Z",
            }
        ],
        "summary": f"One customer matches that email: customer_id {CUSTOMER['id']}.",
    }
    assert dict(store.requests[0].url.params) == {"email": "JANE@example.com"}


async def test_no_match_is_an_empty_list_not_an_error(client: Client, store: FakeStore) -> None:
    store.then(json_reply(200, {"customers": []}))

    result = await find(client, email="nobody@example.com")

    assert not result.is_error
    assert result.structured_content is not None
    assert result.structured_content["matches"] == []
    assert result.structured_content["summary"].startswith("No customer matches that email")


@pytest.mark.parametrize(
    "arguments", [{}, {"email": "a@example.com", "name": "Jane"}], ids=["neither", "both"]
)
async def test_exactly_one_of_email_or_name(
    client: Client, store: FakeStore, arguments: dict[str, str]
) -> None:
    result = await find(client, **arguments)

    assert result.is_error
    assert "Send exactly one of email or name." in text(result)
    assert store.requests == []


# ---- store failures become isError, never a crash --------------------------------------------


async def test_a_one_letter_name_is_refused_before_the_store(
    client: Client, store: FakeStore
) -> None:
    result = await find(client, name="J")

    assert result.is_error
    assert "at least 2 characters" in text(result)
    assert store.requests == []


async def test_a_store_error_is_a_tool_error_with_its_details(
    client: Client, store: FakeStore
) -> None:
    """The store's 400 says only "Invalid request."; the details say what was wrong."""
    problem = {"loc": ["query", "name"], "msg": "String should have at least 2 characters"}
    store.then(json_reply(400, envelope("validation_error", "Invalid request.", errors=[problem])))

    result = await find(client, name="Jane")

    assert result.is_error
    assert result.structured_content is None
    assert (
        "Invalid request. name: String should have at least 2 characters."
        " (store error: validation_error)"
    ) in text(result)


async def test_the_retry_hint_is_not_repeated(client: Client, store: FakeStore) -> None:
    store.then(
        json_reply(
            429,
            envelope("rate_limited", "Too many requests; retry after 30 seconds."),
            {"Retry-After": "30"},
        )
    )

    result = await find(client, name="Jane")

    assert text(result).lower().count("retry after") == 1


async def test_a_long_rate_limit_says_when_to_retry(client: Client, store: FakeStore) -> None:
    store.then(
        json_reply(429, envelope("rate_limited", "Too many requests."), {"Retry-After": "30"})
    )

    result = await find(client, name="Jane")

    assert result.is_error
    assert "Retry after 30 seconds." in text(result)


async def test_an_unreachable_store_is_a_tool_error(client: Client, store: FakeStore) -> None:
    store.then(httpx2.ConnectError("Connection refused"))

    result = await find(client, email="jane@example.com")

    assert result.is_error
    assert "Could not reach the store" in text(result)
    assert "(store error: unreachable)" in text(result)


async def test_a_renamed_field_is_a_tool_error(client: Client, store: FakeStore) -> None:
    renamed = {**CUSTOMER, "mail": CUSTOMER["email"]}
    del renamed["email"]
    store.then(json_reply(200, {"customers": [renamed]}))

    result = await find(client, email="jane@example.com")

    assert result.is_error
    assert "(store error: bad_response)" in text(result)


# ---- masking ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("email", "masked"),
    [
        ("jane.okafor@example.com", "j***@example.com"),
        ("j@example.com", "j***@example.com"),
        ("@example.com", "***@example.com"),
        ("not-an-email", "***"),
    ],
)
def test_mask_email(email: str, masked: str) -> None:
    assert mask_email(email) == masked
