"""list_orders, get_order and check_refund_eligibility through the in-memory MCP client."""

from typing import Any

import pytest
from mcp.client import Client
from mcp.types import CallToolResult

from .conftest import (
    ELIGIBILITY,
    ORDER_DETAIL,
    ORDER_ITEM,
    ORDER_SUMMARY,
    TICKET_FILED_ON,
    FakeStore,
    envelope,
    json_reply,
    text,
)

pytestmark = pytest.mark.anyio

REFUND = {
    "id": 5,
    "order_id": 12,
    "order_item_id": 31,
    "amount_cents": 1000,
    "method": "original_payment",
    "reason": "damaged",
    "rule": "R2",
    "approved_by": None,
    "created_at": "2026-05-10T09:00:00Z",
}
RETURN = {
    "id": 8,
    "order_item_id": 31,
    "refund_id": 5,
    "replacement_id": None,
    "status": "awaiting",
    "created_at": "2026-05-10T09:00:00Z",
}
REPLACEMENT = {
    "id": 3,
    "order_item_id": 31,
    "status": "shipped",
    "created_at": "2026-05-11T09:00:00Z",
}
INELIGIBLE = {
    **ELIGIBILITY,
    "reason": "changed_mind",
    "eligible": False,
    "rule": "R6",
    "remedies": [],
    "method": None,
    "max_refund_cents": 0,
    "explanation": "Delivered 120 days ago: past every refund window.",
}


async def call(client: Client, case_id: str, tool: str, **arguments: Any) -> CallToolResult:
    return await client.call_tool(tool, {"case_id": case_id, **arguments})


def structured(result: CallToolResult) -> dict[str, Any]:
    assert not result.is_error, text(result)
    assert result.structured_content is not None
    return result.structured_content


def not_found(message: str, **details: Any) -> Any:
    return json_reply(404, envelope("not_found", message, **details))


# ---- what a host sees ------------------------------------------------------------------------


READ_TOOLS = {"find_customer", "list_orders", "get_order", "check_refund_eligibility"}


async def test_the_read_tools_are_listed_read_only(client: Client) -> None:
    tools = {t.name: t for t in (await client.list_tools()).tools}

    assert set(tools) == READ_TOOLS | {
        "open_case",
        "issue_refund",
        "create_replacement",
        "cancel_order",
        "reply_to_ticket",
        "escalate_ticket",
    }
    for tool in (tools[name] for name in READ_TOOLS):
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True, tool.name
        assert tool.annotations.open_world_hint is False, tool.name
        assert tool.output_schema is not None, tool.name


@pytest.mark.parametrize(
    ("tool", "arguments", "required"),
    [
        ("list_orders", {"case_id", "customer_id", "status"}, ["case_id", "customer_id"]),
        ("get_order", {"case_id", "order_id"}, ["case_id", "order_id"]),
        (
            "check_refund_eligibility",
            {"case_id", "order_item_id", "reason"},
            ["case_id", "order_item_id", "reason"],
        ),
    ],
)
async def test_the_model_sends_the_case_but_never_as_of(
    client: Client, tool: str, arguments: set[str], required: list[str]
) -> None:
    """#52: every tool after open_case takes the case; as_of comes from the case."""
    [listed] = [t for t in (await client.list_tools()).tools if t.name == tool]

    assert set(listed.input_schema["properties"]) == arguments
    assert sorted(listed.input_schema["required"]) == sorted(required)


async def test_the_reason_is_an_enum_the_model_can_read(client: Client) -> None:
    [tool] = [t for t in (await client.list_tools()).tools if t.name == "check_refund_eligibility"]

    reason = tool.input_schema["properties"]["reason"]
    reasons = tool.input_schema["$defs"]["Reason"]["enum"]
    assert reasons == ["damaged", "defective", "changed_mind", "not_delivered"]
    assert "arrived broken" in reason["description"]


# ---- list_orders -----------------------------------------------------------------------------


async def test_list_orders_renames_ids_for_the_model(
    case_id: str, client: Client, store: FakeStore
) -> None:
    content = structured(await call(client, case_id, "list_orders", customer_id=7))

    assert content == {
        "customer_id": 7,
        "orders": [
            {
                "order_id": 12,
                "status": "delivered",
                "placed_at": "2026-05-01T10:00:00Z",
                "shipped_at": "2026-05-02T10:00:00Z",
                "delivered_at": "2026-05-05T10:00:00Z",
                "expected_by": "2026-05-06",
                "cancelled_at": None,
                "total_cents": 4999,
                "refunded_cents": 0,
                "items": [{"order_item_id": 31, "sku": "KTL-01", "name": "Kettle", "qty": 1}],
            }
        ],
        "summary": "One order: order_id 12.",
    }
    assert dict(store.requests[0].url.params) == {"customer_id": "7"}


async def test_list_orders_passes_the_status_filter(
    case_id: str, client: Client, store: FakeStore
) -> None:
    store.then(json_reply(200, {"orders": []}))

    content = structured(
        await call(client, case_id, "list_orders", customer_id=7, status="shipped")
    )

    assert dict(store.requests[0].url.params) == {"customer_id": "7", "status": "shipped"}
    assert content["orders"] == []
    assert content["summary"] == "Customer 7 has no shipped orders."


async def test_several_orders_tell_the_model_not_to_guess(
    case_id: str, client: Client, store: FakeStore
) -> None:
    store.then(json_reply(200, {"orders": [ORDER_SUMMARY, {**ORDER_SUMMARY, "id": 11}]}))

    content = structured(await call(client, case_id, "list_orders", customer_id=7))

    assert [o["order_id"] for o in content["orders"]] == [12, 11]
    assert content["summary"].startswith("2 orders, newest first.")
    assert "ask the customer which order" in content["summary"]


async def test_an_unknown_customer_says_where_to_get_the_id(
    case_id: str, client: Client, store: FakeStore
) -> None:
    store.then(not_found("No customer with id 999.", customer_id=999))

    result = await call(client, case_id, "list_orders", customer_id=999)

    assert result.is_error
    assert text(result) == (
        "Error executing tool list_orders: No customer with id 999. (store error: not_found)"
        " Next: Check the customer_id: find_customer gives it."
    )


async def test_an_id_below_one_is_refused_before_the_store(
    case_id: str, client: Client, store: FakeStore
) -> None:
    result = await call(client, case_id, "list_orders", customer_id=0)

    assert result.is_error
    assert store.requests == []


# ---- get_order -------------------------------------------------------------------------------


async def test_get_order_shows_everything_done_so_far(
    case_id: str, client: Client, store: FakeStore
) -> None:
    refunded_item = {**ORDER_ITEM, "refunded_cents": 1000, "remaining_cents": 3999}
    store.then(
        json_reply(
            200,
            {
                **ORDER_DETAIL,
                "refunded_cents": 1000,
                "items": [refunded_item],
                "refunds": [REFUND],
                "returns": [RETURN],
                "replacements": [REPLACEMENT],
            },
        )
    )

    content = structured(await call(client, case_id, "get_order", order_id=12))

    assert content["order_id"] == 12
    assert content["customer_id"] == 7
    assert content["items"] == [
        {
            "order_item_id": 31,
            "sku": "KTL-01",
            "name": "Kettle",
            "qty": 1,
            "unit_price_cents": 4999,
            "paid_cents": 4999,
            "refunded_cents": 1000,
            "remaining_cents": 3999,
        }
    ]
    assert content["refunds"] == [
        {
            "refund_id": 5,
            "order_item_id": 31,
            "amount_cents": 1000,
            "method": "original_payment",
            "reason": "damaged",
            "rule": "R2",
            "approved_by": None,
            "created_at": "2026-05-10T09:00:00Z",
        }
    ]
    assert content["returns"] == [
        {
            "return_id": 8,
            "order_item_id": 31,
            "refund_id": 5,
            "replacement_id": None,
            "status": "awaiting",
            "created_at": "2026-05-10T09:00:00Z",
        }
    ]
    assert content["replacements"] == [
        {
            "replacement_id": 3,
            "order_item_id": 31,
            "status": "shipped",
            "created_at": "2026-05-11T09:00:00Z",
        }
    ]
    assert store.requests[0].url.path == "/v1/orders/12"


async def test_an_unknown_order_says_where_to_get_the_id(
    case_id: str, client: Client, store: FakeStore
) -> None:
    store.then(not_found("No order with id 999.", order_id=999))

    result = await call(client, case_id, "get_order", order_id=999)

    assert result.is_error
    assert "No order with id 999." in text(result)
    assert text(result).endswith("Check the order_id: list_orders gives the customer's.")


# ---- check_refund_eligibility ----------------------------------------------------------------


async def test_an_eligible_item_gives_the_rule_and_the_maximum(
    case_id: str, client: Client, store: FakeStore
) -> None:
    content = structured(
        await call(client, case_id, "check_refund_eligibility", order_item_id=31, reason="damaged")
    )

    assert content == ELIGIBILITY
    assert store.requests[0].url.path == "/v1/order-items/31/eligibility"
    # The case's as_of (the day the ticket was filed), not the store's today.
    assert dict(store.requests[0].url.params) == {"reason": "damaged", "as_of": TICKET_FILED_ON}


async def test_an_ineligible_item_is_a_result_not_an_error(
    case_id: str, client: Client, store: FakeStore
) -> None:
    store.then(json_reply(200, INELIGIBLE))

    result = await call(
        client, case_id, "check_refund_eligibility", order_item_id=31, reason="changed_mind"
    )

    content = structured(result)
    assert content["eligible"] is False
    assert content["rule"] == "R6"
    assert content["remedies"] == []
    assert content["max_refund_cents"] == 0
    assert content["explanation"] == INELIGIBLE["explanation"]


async def test_a_reason_outside_the_list_is_refused_before_the_store(
    case_id: str, client: Client, store: FakeStore
) -> None:
    result = await call(
        client, case_id, "check_refund_eligibility", order_item_id=31, reason="broken"
    )

    assert result.is_error
    assert store.requests == []


async def test_an_unknown_item_warns_against_an_order_id(
    case_id: str, client: Client, store: FakeStore
) -> None:
    store.then(not_found("No order item with id 12.", order_item_id=12))

    result = await call(
        client, case_id, "check_refund_eligibility", order_item_id=12, reason="damaged"
    )

    assert result.is_error
    assert text(result).endswith(
        "Check the order_item_id: it is an item's id from get_order or list_orders, "
        "not an order_id."
    )


# ---- store failures, every tool --------------------------------------------------------------

CALLS = [
    ("list_orders", {"customer_id": 7}),
    ("get_order", {"order_id": 12}),
    ("check_refund_eligibility", {"order_item_id": 31, "reason": "damaged"}),
]


@pytest.mark.parametrize(("tool", "arguments"), CALLS, ids=[c[0] for c in CALLS])
async def test_a_store_error_is_a_tool_error(
    case_id: str, client: Client, store: FakeStore, tool: str, arguments: dict[str, Any]
) -> None:
    store.then(json_reply(401, envelope("unauthorized", "Missing or unknown API key.")))

    result = await call(client, case_id, tool, **arguments)

    assert result.is_error
    assert result.structured_content is None
    assert "Missing or unknown API key. (store error: unauthorized)" in text(result)
    assert "Check the" not in text(result)  # the unknown-id hint is for 404s only


@pytest.mark.parametrize(("tool", "arguments"), CALLS, ids=[c[0] for c in CALLS])
async def test_a_renamed_field_is_a_tool_error(
    case_id: str, client: Client, store: FakeStore, tool: str, arguments: dict[str, Any]
) -> None:
    """The store's `rename` fault: a field we read is missing, so it's an error, not a None."""
    body = {"orders": [{**ORDER_SUMMARY, "status_": "delivered"}]}
    del body["orders"][0]["status"]
    renamed = {
        "list_orders": body,
        "get_order": {k: v for k, v in ORDER_DETAIL.items() if k != "items"},
        "check_refund_eligibility": {
            k: v for k, v in ELIGIBILITY.items() if k != "max_refund_cents"
        },
    }[tool]
    store.then(json_reply(200, renamed))

    result = await call(client, case_id, tool, **arguments)

    assert result.is_error
    assert "(store error: bad_response)" in text(result)
