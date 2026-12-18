"""`reply_to_ticket` and `escalate_ticket` through the whole protocol in memory.

What matters: the ticket comes from the case, never the model; a retried reply is posted once;
the store's lifecycle refusals (escalated and resolved are final) come back readable.
"""

import json
import re
from typing import Any

import httpx2
import pytest
from mcp.client import Client

from .conftest import (
    TICKET_DETAIL,
    TICKET_MESSAGE,
    TICKET_OPEN,
    FakeStore,
    envelope,
    json_reply,
    text,
)

pytestmark = pytest.mark.anyio

SHA256_HEX = re.compile(r"[0-9a-f]{64}")
FAKE_CASE = "case_0000000000000000"
HANDOFF = {"reason": "Refund over $200 needs a manager", "summary": "Zoe, order 12, $349 cookware."}
FINAL = "The ticket is escalated, which is final: it can't take a message."


async def open_case(client: Client, ticket_id: int = 40) -> str:
    result = await client.call_tool("open_case", {"ticket_id": ticket_id})
    assert result.structured_content is not None, text(result)
    return result.structured_content["case_id"]


def writes(store: FakeStore) -> list[httpx2.Request]:
    return [r for r in store.requests if r.method == "POST"]


def replied(*, replayed: bool = False) -> httpx2.Response:
    headers = {"Idempotent-Replayed": "true"} if replayed else None
    return json_reply(201, TICKET_MESSAGE, headers=headers)


def escalated_reply(**handoff: str) -> httpx2.Response:
    escalation = {**TICKET_DETAIL["escalation"], **handoff}
    return json_reply(200, {**TICKET_DETAIL, "escalation": escalation})


# ---- what a host sees ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "arguments", "open_world"),
    [
        ("reply_to_ticket", {"case_id", "message"}, True),
        ("escalate_ticket", {"case_id", "reason", "summary"}, False),
    ],
)
async def test_neither_tool_takes_a_ticket_id(
    client: Client, name: str, arguments: set[str], open_world: bool
) -> None:
    [tool] = [t for t in (await client.list_tools()).tools if t.name == name]

    assert set(tool.input_schema["properties"]) == arguments
    assert set(tool.input_schema["required"]) == arguments
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is False
    assert tool.annotations.destructive_hint is False
    assert tool.annotations.idempotent_hint is True
    assert tool.annotations.open_world_hint is open_world


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("reply_to_ticket", {"message": "Hello"}),
        ("escalate_ticket", HANDOFF),
    ],
)
async def test_a_made_up_case_id_is_refused_before_the_store(
    client: Client, store: FakeStore, name: str, arguments: dict[str, Any]
) -> None:
    result = await client.call_tool(name, {"case_id": FAKE_CASE, **arguments})

    assert result.is_error is True
    assert "open_case" in text(result)
    assert store.requests == []


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("reply_to_ticket", {"message": "  \n "}),
        ("escalate_ticket", {**HANDOFF, "reason": " "}),
        ("escalate_ticket", {**HANDOFF, "reason": "Two\nlines"}),
        ("escalate_ticket", {**HANDOFF, "summary": "\t"}),
    ],
)
async def test_blank_text_never_reaches_the_store(
    client: Client, store: FakeStore, name: str, arguments: dict[str, Any]
) -> None:
    case_id = await open_case(client)

    result = await client.call_tool(name, {"case_id": case_id, **arguments})

    assert result.is_error is True
    assert writes(store) == []


# ---- reply_to_ticket ---------------------------------------------------------------------------


async def test_a_reply_goes_to_the_cases_ticket(client: Client, store: FakeStore) -> None:
    store.then(json_reply(200, {**TICKET_OPEN, "id": 41}))
    case_id = await open_case(client, 41)
    store.then(replied())

    result = await client.call_tool(
        "reply_to_ticket", {"case_id": case_id, "message": "Your refund is on its way."}
    )

    assert result.is_error is False, text(result)
    [request] = writes(store)
    assert request.url.path == "/v1/tickets/41/messages"
    assert request.headers["X-Case-Id"] == case_id
    assert SHA256_HEX.fullmatch(request.headers["Idempotency-Key"])
    assert json.loads(request.content) == {"body": "Your refund is on its way."}
    assert result.structured_content == {
        "message_id": 301,
        "ticket_id": 41,
        "sent_at": "2026-06-01T12:00:00Z",
        "replayed": False,
        "summary": (
            "Reply posted to ticket 41 (message 301). The ticket now waits for the customer."
        ),
    }


async def test_the_same_reply_twice_is_posted_once(client: Client, store: FakeStore) -> None:
    case_id = await open_case(client)
    store.then(replied(), replied(replayed=True))
    arguments = {"case_id": case_id, "message": "Your refund is on its way."}

    await client.call_tool("reply_to_ticket", arguments)
    again = await client.call_tool("reply_to_ticket", arguments)
    await client.call_tool("reply_to_ticket", {**arguments, "message": "One more thing."})

    keys = [r.headers["Idempotency-Key"] for r in writes(store)]
    assert keys[0] == keys[1] != keys[2]
    assert again.structured_content is not None
    assert again.structured_content["replayed"] is True
    assert "wasn't sent again" in again.structured_content["summary"]


async def test_replying_to_an_escalated_ticket_is_a_readable_refusal(
    client: Client, store: FakeStore
) -> None:
    case_id = await open_case(client)
    store.then(
        json_reply(
            409,
            envelope(
                "invalid_ticket_state", FINAL, ticket_id=40, status="escalated", action="message"
            ),
        )
    )

    result = await client.call_tool("reply_to_ticket", {"case_id": case_id, "message": "Hi"})

    assert result.is_error is True
    assert FINAL in text(result)
    assert "status=escalated" in text(result)
    assert "may have done this anyway" not in text(result)


# ---- escalate_ticket ---------------------------------------------------------------------------


async def test_an_escalation_goes_to_the_cases_ticket_without_a_key(
    client: Client, store: FakeStore
) -> None:
    case_id = await open_case(client)
    store.then(escalated_reply(**HANDOFF))

    result = await client.call_tool("escalate_ticket", {"case_id": case_id, **HANDOFF})

    assert result.is_error is False, text(result)
    [request] = writes(store)
    assert request.url.path == "/v1/tickets/40/escalate"
    assert request.headers["X-Case-Id"] == case_id
    assert "Idempotency-Key" not in request.headers  # the spec has none for escalate
    assert json.loads(request.content) == HANDOFF
    out = result.structured_content
    assert out is not None
    assert (out["ticket_id"], out["status"]) == (40, "escalated")
    assert (out["reason"], out["handoff_summary"]) == (HANDOFF["reason"], HANDOFF["summary"])
    assert "Escalated is final" in out["summary"]


async def test_escalating_again_differently_is_a_readable_refusal(
    client: Client, store: FakeStore
) -> None:
    case_id = await open_case(client)
    message = "The ticket is already escalated with a different reason or summary."
    store.then(
        json_reply(
            409,
            envelope(
                "invalid_ticket_state", message, ticket_id=40, status="escalated", action="escalate"
            ),
        )
    )

    result = await client.call_tool(
        "escalate_ticket", {"case_id": case_id, **HANDOFF, "reason": "Something else"}
    )

    assert result.is_error is True
    assert message in text(result)
    assert "status=escalated, action=escalate" in text(result)
