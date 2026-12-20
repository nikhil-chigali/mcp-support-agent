"""`cancel_order` and `create_replacement` through the whole protocol in memory.

Same promises as `issue_refund`: the model names the order or the line and nothing that makes
the write safe; the key comes from the case, so a repeat in one case happens once and says so;
the store's refusals come back readable.
"""

import json
import re
from typing import Any

import httpx2
import pytest
from mcp.client import Client

from .conftest import (
    CANCEL_OUT,
    REPLACEMENT_OUT,
    TICKET_FILED_ON,
    TICKET_OPEN,
    FakeStore,
    envelope,
    json_reply,
    text,
)

pytestmark = pytest.mark.anyio

SHA256_HEX = re.compile(r"[0-9a-f]{64}")
FAKE_CASE = "case_0000000000000000"
CANCEL_PATH = re.compile(r"/v1/orders/\d+/cancel")


def reply(
    body: dict[str, Any],
    status: int,
    changes: dict[str, Any] | None = None,
    *,
    replayed: bool = False,
) -> httpx2.Response:
    headers = {"Idempotent-Replayed": "true"} if replayed else None
    return json_reply(status, {**body, **(changes or {})}, headers=headers)


async def open_case(client: Client, ticket_id: int = 40) -> str:
    result = await client.call_tool("open_case", {"ticket_id": ticket_id})
    assert result.structured_content is not None, text(result)
    return result.structured_content["case_id"]


def writes(store: FakeStore) -> list[httpx2.Request]:
    return [r for r in store.requests if r.method == "POST"]


async def schema(client: Client, name: str) -> Any:
    [tool] = [t for t in (await client.list_tools()).tools if t.name == name]
    return tool


# ---- what a host sees ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("cancel_order", {"case_id", "order_id"}),
        ("create_replacement", {"case_id", "order_item_id", "reason"}),  # no qty: the whole line
    ],
)
async def test_the_model_sets_no_key_and_no_approval(
    client: Client, name: str, arguments: set[str]
) -> None:
    tool = await schema(client, name)

    assert set(tool.input_schema["properties"]) == arguments
    assert set(tool.input_schema["required"]) == arguments
    assert tool.annotations is not None
    assert tool.annotations.destructive_hint is True
    assert tool.annotations.idempotent_hint is True
    assert tool.annotations.read_only_hint is False


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("cancel_order", {"order_id": 7}),
        ("create_replacement", {"order_item_id": 31, "reason": "damaged"}),
    ],
)
async def test_a_made_up_case_id_is_refused_before_the_store(
    client: Client, store: FakeStore, name: str, arguments: dict[str, Any]
) -> None:
    result = await client.call_tool(name, {"case_id": FAKE_CASE, **arguments})

    assert result.is_error is True
    assert "open_case" in text(result)
    assert store.requests == []


# ---- cancel_order ------------------------------------------------------------------------------


async def test_a_cancel_sends_the_case_and_a_derived_key(client: Client, store: FakeStore) -> None:
    case_id = await open_case(client)
    store.then(reply(CANCEL_OUT, 200))

    result = await client.call_tool("cancel_order", {"case_id": case_id, "order_id": 7})

    assert result.is_error is False, text(result)
    [request] = writes(store)
    assert request.url.path == "/v1/orders/7/cancel"
    assert request.headers["X-Case-Id"] == case_id
    assert SHA256_HEX.fullmatch(request.headers["Idempotency-Key"])
    assert json.loads(request.content) == {}  # no approved_by
    out = result.structured_content
    assert out is not None
    assert out["status"] == "cancelled"
    assert out["order_id"] == CANCEL_OUT["order"]["id"]
    assert out["total_refunded_cents"] == 4999
    assert [set(r) for r in out["refunds"]] == [
        {"refund_id", "order_item_id", "amount_cents", "method", "rule"}
    ]
    assert out["replayed"] is False
    assert out["summary"].startswith("Cancelled order")


async def test_cancelling_twice_in_a_case_refunds_once_and_says_so(
    client: Client, store: FakeStore
) -> None:
    case_id = await open_case(client)
    store.then(reply(CANCEL_OUT, 200), reply(CANCEL_OUT, 200, replayed=True))

    first = await client.call_tool("cancel_order", {"case_id": case_id, "order_id": 7})
    again = await client.call_tool("cancel_order", {"case_id": case_id, "order_id": 7})

    assert len({r.headers["Idempotency-Key"] for r in writes(store)}) == 1
    assert first.structured_content is not None and again.structured_content is not None
    assert again.structured_content["replayed"] is True
    assert "already cancelled in this case" in again.structured_content["summary"]
    assert "Nothing new was refunded" in again.structured_content["summary"]


async def test_another_case_or_order_is_another_cancel_key(
    client: Client, store: FakeStore
) -> None:
    store.then(json_reply(200, TICKET_OPEN), json_reply(200, {**TICKET_OPEN, "id": 41}))
    case_a, case_b = await open_case(client, 40), await open_case(client, 41)

    for case_id, order_id in [(case_a, 7), (case_b, 7), (case_a, 8)]:
        await client.call_tool("cancel_order", {"case_id": case_id, "order_id": order_id})

    assert len({r.headers["Idempotency-Key"] for r in writes(store)}) == 3


async def test_cancelling_a_shipped_order_is_a_readable_refusal(
    client: Client, store: FakeStore
) -> None:
    case_id = await open_case(client)
    message = "Only an order that hasn't shipped can be cancelled; this one is shipped."
    store.then(json_reply(409, envelope("order_not_cancellable", message, status="shipped")))

    result = await client.call_tool("cancel_order", {"case_id": case_id, "order_id": 7})

    assert result.is_error is True
    assert message in text(result)
    assert "status=shipped" in text(result)
    assert "may have done this anyway" not in text(result)


async def test_an_unknown_order_says_where_to_get_the_id(client: Client, store: FakeStore) -> None:
    case_id = await open_case(client)
    store.then(json_reply(404, envelope("not_found", "No order with id 999.", order_id=999)))

    result = await client.call_tool("cancel_order", {"case_id": case_id, "order_id": 999})

    assert result.is_error is True
    assert "list_orders gives it" in text(result)


# ---- create_replacement ------------------------------------------------------------------------


async def test_a_replacement_sends_the_case_and_a_derived_key(
    client: Client, store: FakeStore
) -> None:
    case_id = await open_case(client)
    store.then(reply(REPLACEMENT_OUT, 201, {"return": {"return_id": 6, "status": "awaiting"}}))

    result = await client.call_tool(
        "create_replacement", {"case_id": case_id, "order_item_id": 31, "reason": "damaged"}
    )

    assert result.is_error is False, text(result)
    [request] = writes(store)
    assert request.url.path == "/v1/replacements"
    assert request.headers["X-Case-Id"] == case_id
    assert SHA256_HEX.fullmatch(request.headers["Idempotency-Key"])
    assert json.loads(request.content) == {
        "order_item_id": 31,
        "reason": "damaged",
        "as_of": TICKET_FILED_ON,  # the case's, never the model's
    }
    assert result.structured_content == {
        "replacement_id": 9,
        "order_item_id": 31,
        "status": "created",
        "rule": "R2",
        "return_required": True,
        "return_id": 6,
        "replayed": False,
        "summary": (
            "A replacement for item 31 is on its way under R2 (replacement 9). "
            "The customer must send the item back (return 6)."
        ),
    }


async def test_replacing_twice_in_a_case_creates_one_and_says_so(
    client: Client, store: FakeStore
) -> None:
    case_id = await open_case(client)
    store.then(reply(REPLACEMENT_OUT, 201), reply(REPLACEMENT_OUT, 201, replayed=True))
    arguments = {"case_id": case_id, "order_item_id": 31, "reason": "damaged"}

    await client.call_tool("create_replacement", arguments)
    again = await client.call_tool("create_replacement", {**arguments, "reason": "defective"})

    assert len({r.headers["Idempotency-Key"] for r in writes(store)}) == 1  # reason isn't in it
    assert again.structured_content is not None
    assert again.structured_content["replayed"] is True
    assert again.structured_content["return_required"] is False
    assert again.structured_content["summary"].startswith("Already replaced in this case")


@pytest.mark.parametrize(
    ("code", "message", "details", "shown"),
    [
        (
            "remedy_not_allowed",
            "R5 allows refund, not replacement.",
            {"rule": "R5", "remedies": ["refund"]},
            "rule=R5",
        ),
        ("not_eligible", "Delivered 95 days ago: past every window.", {"rule": None}, "(store"),
    ],
)
async def test_a_replacement_the_policy_refuses_is_readable(
    client: Client,
    store: FakeStore,
    code: str,
    message: str,
    details: dict[str, Any],
    shown: str,
) -> None:
    case_id = await open_case(client)
    store.then(json_reply(422, envelope(code, message, **details)))

    result = await client.call_tool(
        "create_replacement", {"case_id": case_id, "order_item_id": 31, "reason": "changed_mind"}
    )

    assert result.is_error is True
    assert message in text(result)
    assert shown in text(result)
    assert f"(store error: {code})" in text(result)
