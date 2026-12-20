"""`issue_refund` through the whole protocol in memory, over the fake store.

What matters: the model sets the item, amount and reason and nothing else; the key comes from
the case, so a repeat in the same case refunds once and says so; the store's refusals come
back readable, with the numbers in cents.
"""

import json
import re
from datetime import date
from typing import Any

import httpx2
import pytest
from mcp.client import Client

from mcp_server.cases import Case, idempotency_key

from .conftest import (
    REFUND_OUT,
    TICKET_FILED_ON,
    TICKET_OPEN,
    FakeStore,
    envelope,
    json_reply,
    text,
)

pytestmark = pytest.mark.anyio

SHA256_HEX = re.compile(r"[0-9a-f]{64}")
REFUND = {"order_item_id": 31, "amount_cents": 4999, "reason": "damaged"}


def refunded(changes: dict[str, Any] | None = None, *, replayed: bool = False) -> httpx2.Response:
    headers = {"Idempotent-Replayed": "true"} if replayed else None
    return json_reply(201, {**REFUND_OUT, **(changes or {})}, headers=headers)


async def open_case(client: Client, ticket_id: int = 40) -> str:
    result = await client.call_tool("open_case", {"ticket_id": ticket_id})
    assert result.structured_content is not None, text(result)
    return result.structured_content["case_id"]


async def refund(client: Client, case_id: str, **changes: Any) -> Any:
    return await client.call_tool("issue_refund", {"case_id": case_id, **REFUND, **changes})


def refund_requests(store: FakeStore) -> list[httpx2.Request]:
    return [r for r in store.requests if r.url.path == "/v1/refunds"]


# ---- what a host sees ------------------------------------------------------------------------


async def test_the_model_sets_only_the_item_amount_and_reason(client: Client) -> None:
    """No argument for the key, approved_by, as_of or the method: the server and store own them."""
    [tool] = [t for t in (await client.list_tools()).tools if t.name == "issue_refund"]

    arguments = {"case_id", "order_item_id", "amount_cents", "reason"}
    assert set(tool.input_schema["properties"]) == arguments
    assert set(tool.input_schema["required"]) == arguments
    assert tool.annotations is not None
    assert tool.annotations.destructive_hint is True
    assert tool.annotations.idempotent_hint is True
    assert tool.annotations.read_only_hint is False


@pytest.mark.parametrize(
    "changes", [{"amount_cents": 0}, {"amount_cents": 49.99}, {"order_item_id": 0}]
)
async def test_bad_amounts_and_ids_never_reach_the_store(
    client: Client, store: FakeStore, changes: dict[str, Any]
) -> None:
    case_id = await open_case(client)

    result = await refund(client, case_id, **changes)

    assert result.is_error is True
    assert refund_requests(store) == []


async def test_a_made_up_case_id_is_refused_before_the_store(
    client: Client, store: FakeStore
) -> None:
    result = await refund(client, "case_0000000000000000")

    assert result.is_error is True
    assert "open_case" in text(result)
    assert store.requests == []


# ---- refunding -------------------------------------------------------------------------------


async def test_a_refund_sends_the_case_and_a_derived_key(client: Client, store: FakeStore) -> None:
    case_id = await open_case(client)
    store.then(refunded())

    result = await refund(client, case_id)

    assert result.is_error is False, text(result)
    [request] = refund_requests(store)
    assert request.method == "POST"
    assert request.headers["X-Case-Id"] == case_id
    assert SHA256_HEX.fullmatch(request.headers["Idempotency-Key"])
    # The server adds the case's as_of; no approved_by, and no method (the store picks it).
    assert json.loads(request.content) == {**REFUND, "as_of": TICKET_FILED_ON}
    assert result.structured_content == {
        "refund_id": 88,
        "order_item_id": 31,
        "amount_cents": 4999,
        "method": "original_payment",
        "rule": "R2",
        "return_required": True,
        "return_id": 5,
        "item_refunded_total_cents": 4999,
        "replayed": False,
        "summary": (
            "Refunded 4999 cents for item 31 to original_payment under R2 (refund 88). "
            "The customer must send the item back (return 5)."
        ),
    }


async def test_no_return_means_none_to_expect(client: Client, store: FakeStore) -> None:
    case_id = await open_case(client)
    store.then(refunded({"return": None}))

    result = await refund(client, case_id)

    assert result.structured_content is not None
    assert (
        result.structured_content["return_required"],
        result.structured_content["return_id"],
    ) == (
        False,
        None,
    )
    assert "send the item back" not in result.structured_content["summary"]


async def test_the_same_refund_twice_in_a_case_sends_the_same_key_and_says_replayed(
    client: Client, store: FakeStore
) -> None:
    case_id = await open_case(client)
    store.then(refunded(), refunded(replayed=True))

    first = await refund(client, case_id)
    again = await refund(client, case_id)

    keys = {r.headers["Idempotency-Key"] for r in refund_requests(store)}
    assert len(keys) == 1
    assert first.structured_content is not None and again.structured_content is not None
    assert first.structured_content["replayed"] is False
    assert again.structured_content["replayed"] is True
    assert again.structured_content["summary"].startswith("Already refunded in this case")


async def test_another_case_or_amount_is_another_key(client: Client, store: FakeStore) -> None:
    store.then(json_reply(200, TICKET_OPEN), json_reply(200, {**TICKET_OPEN, "id": 41}))
    case_a = await open_case(client, 40)
    case_b = await open_case(client, 41)

    await refund(client, case_a)
    await refund(client, case_b)
    await refund(client, case_a, amount_cents=1000)
    await refund(client, case_a, reason="defective")  # same item and amount: same attempt

    keys = [r.headers["Idempotency-Key"] for r in refund_requests(store)]
    assert len(set(keys[:3])) == 3
    assert keys[3] == keys[0]


def test_the_key_keeps_its_parts_apart() -> None:
    case = Case(case_id="case_0123456789abcdef", ticket_id=40, as_of=date(2026, 5, 31))

    assert idempotency_key(case, "issue_refund", 1, 23) != idempotency_key(
        case, "issue_refund", 12, 3
    )
    assert idempotency_key(case, "issue_refund", 1) != idempotency_key(case, "cancel_order", 1)


# ---- refusals ----------------------------------------------------------------------------------


async def test_over_the_maximum_names_the_maximum_in_cents(
    client: Client, store: FakeStore
) -> None:
    case_id = await open_case(client)
    store.then(
        json_reply(
            422,
            envelope(
                "amount_exceeds_max",
                "$49.99 is more than the $38.00 R6 allows.",
                amount_cents=4999,
                max_refund_cents=3800,
            ),
        )
    )

    result = await refund(client, case_id)

    assert result.is_error is True
    assert "max_refund_cents=3800" in text(result)
    assert "(store error: amount_exceeds_max)" in text(result)


async def test_a_refund_that_needs_a_manager_is_a_readable_refusal(
    client: Client, store: FakeStore
) -> None:
    case_id = await open_case(client)
    message = (
        "This refund takes the order's total refunded to $250.00, over $200.00: "
        "a manager must approve it."
    )
    store.then(
        json_reply(
            403,
            envelope(
                "approval_required",
                message,
                order_refunded_cents=0,
                amount_cents=25000,
                threshold_cents=20000,
            ),
        )
    )

    result = await refund(client, case_id, amount_cents=25000)

    assert result.is_error is True
    assert message in text(result)
    assert "threshold_cents=20000" in text(result)


async def test_a_key_conflict_is_readable_and_keeps_the_key_to_itself(
    client: Client, store: FakeStore
) -> None:
    case_id = await open_case(client)
    store.then(
        json_reply(
            409,
            envelope(
                "idempotency_conflict",
                "This Idempotency-Key was already used with a different request.",
                idempotency_key="secret-ish",
                first_used_for="POST /v1/refunds",
            ),
        )
    )

    result = await refund(client, case_id, reason="defective")

    assert result.is_error is True
    assert "(store error: idempotency_conflict)" in text(result)
    assert "secret-ish" not in text(result)


async def test_a_refund_that_may_have_happened_is_sent_once_and_says_repeating_is_safe(
    client: Client, store: FakeStore
) -> None:
    case_id = await open_case(client)
    store.then(json_reply(500, envelope("internal_error", "Something went wrong.")))

    result = await refund(client, case_id)

    assert result.is_error is True
    assert "may have done this anyway" in text(result)
    assert "exactly the same arguments is safe" in text(result)
    assert len(refund_requests(store)) == 1  # never retried by the server


async def test_after_a_lost_response_the_same_call_replays_with_the_same_key(
    client: Client, store: FakeStore
) -> None:
    """The store committed, then the answer was lost (a 500): the retry the message invites
    sends the same key, so the store replays the refund instead of making a second one."""
    case_id = await open_case(client)
    store.then(json_reply(500, envelope("internal", "Internal error.")))
    store.then(refunded(replayed=True))

    lost = await refund(client, case_id)
    retried = await refund(client, case_id)

    assert lost.is_error is True
    assert "Try once more" in text(lost)
    assert "exactly the same arguments is safe" in text(lost)
    assert retried.is_error is False, text(retried)
    assert retried.structured_content is not None
    assert retried.structured_content["replayed"] is True
    first, second = refund_requests(store)
    assert first.headers["Idempotency-Key"] == second.headers["Idempotency-Key"]
    assert first.content == second.content


async def test_a_plain_refusal_doesnt_say_it_may_have_happened(
    client: Client, store: FakeStore
) -> None:
    case_id = await open_case(client)
    store.then(json_reply(422, envelope("not_eligible", "Past the 90-day window.", rule=None)))

    result = await refund(client, case_id)

    assert result.is_error is True
    assert "may have done this anyway" not in text(result)
