"""StoreClient's writes against a store faked at the transport (`conftest.FakeStore`).

The rule that matters most: a write is sent exactly once, whatever happens. Every failure test
counts the requests. After a failure, `maybe_applied` says whether the write could still have
happened (no answer, a 5xx, an unreadable success) or certainly didn't (a refusal, or a
request that never left).
"""

import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx2
import pytest

from mcp_server.store_client import (
    BAD_RESPONSE,
    HEADER_MAX_LENGTH,
    TIMEOUT,
    UNREACHABLE,
    StoreClient,
    StoreError,
    Written,
)
from mcp_server.store_models import (
    CancelOut,
    EscalateRequest,
    MessageCreate,
    Reason,
    RefundCreate,
    RefundOut,
    ReplacementCreate,
    ReplacementOut,
    ReturnStatus,
    TicketDetail,
    TicketMessage,
)

from .conftest import REFUND_OUT, TEST_KEY, FakeStore, envelope, json_reply

pytestmark = pytest.mark.anyio

CASE = "case_0123456789abcdef"
KEY = "key-for-this-write"

type Call = Callable[[StoreClient], Awaitable[Written[Any]]]

# Each write: how to call it, the path, the exact JSON body, whether it sends a key, the type.
WRITES: dict[str, tuple[Call, str, dict[str, Any], bool, type]] = {
    "create_refund": (
        lambda c: c.create_refund(
            RefundCreate(order_item_id=31, amount_cents=4999, reason=Reason.DAMAGED),
            case_id=CASE,
            idempotency_key=KEY,
        ),
        "/v1/refunds",
        {"order_item_id": 31, "amount_cents": 4999, "reason": "damaged"},  # no nulls sent
        True,
        RefundOut,
    ),
    "cancel_order": (
        lambda c: c.cancel_order(12, case_id=CASE, idempotency_key=KEY),
        "/v1/orders/12/cancel",
        {},
        True,
        CancelOut,
    ),
    "create_replacement": (
        lambda c: c.create_replacement(
            ReplacementCreate(order_item_id=31, reason=Reason.DEFECTIVE),
            case_id=CASE,
            idempotency_key=KEY,
        ),
        "/v1/replacements",
        {"order_item_id": 31, "reason": "defective"},
        True,
        ReplacementOut,
    ),
    "post_message": (
        lambda c: c.post_message(
            40, MessageCreate(body="Your refund is on its way."), case_id=CASE, idempotency_key=KEY
        ),
        "/v1/tickets/40/messages",
        {"body": "Your refund is on its way."},
        True,
        TicketMessage,
    ),
    "escalate_ticket": (
        lambda c: c.escalate_ticket(
            40,
            EscalateRequest(reason="Disputes the policy.", summary="Refused under R6."),
            case_id=CASE,
        ),
        "/v1/tickets/40/escalate",
        {"reason": "Disputes the policy.", "summary": "Refused under R6."},
        False,
        TicketDetail,
    ),
}
each_write = pytest.mark.parametrize("write", WRITES)


async def call(store: FakeStore, settings: Any, write: str) -> Written[Any]:
    async with store.client(settings) as client:
        return await WRITES[write][0](client)


async def failure(store: FakeStore, settings: Any, write: str) -> StoreError:
    with pytest.raises(StoreError) as caught:
        await call(store, settings, write)
    assert len(store.requests) == 1, "a write must be sent exactly once"
    assert store.waits == [], "a write must never wait to retry"
    return caught.value


# ---- what goes out, what comes back ----------------------------------------------------------


@each_write
async def test_a_write_sends_its_body_and_headers_once(
    store: FakeStore, settings: Any, write: str
) -> None:
    _, path, body, keyed, returns = WRITES[write]

    result = await call(store, settings, write)

    [request] = store.requests
    assert (request.method, request.url.path) == ("POST", path)
    assert json.loads(request.content) == body
    assert request.headers["Content-Type"] == "application/json"
    assert request.headers["X-API-Key"] == TEST_KEY
    assert request.headers["X-Case-Id"] == CASE
    assert request.headers.get("Idempotency-Key") == (KEY if keyed else None)
    assert isinstance(result.value, returns)
    assert result.replayed is False


async def test_a_replay_is_a_success_marked_as_a_replay(store: FakeStore, settings: Any) -> None:
    store.then(json_reply(201, REFUND_OUT, headers={"Idempotent-Replayed": "true"}))

    result = await call(store, settings, "create_refund")

    assert result.replayed is True
    assert result.value.refund_id == 88


async def test_the_return_field_is_read(store: FakeStore, settings: Any) -> None:
    """`return` is a Python keyword: the model reads it as `return_`."""
    result = await call(store, settings, "create_refund")

    assert result.value.return_ is not None
    assert (result.value.return_.return_id, result.value.return_.status) == (
        5,
        ReturnStatus.AWAITING,
    )


# ---- failures: never retried, and whether the write may have happened --------------------------


@each_write
async def test_a_500_is_not_retried_and_may_have_happened(
    store: FakeStore, settings: Any, write: str
) -> None:
    store.then(json_reply(500, envelope("internal_error", "Something went wrong.")))

    error = await failure(store, settings, write)

    assert (error.status, error.code, error.maybe_applied) == (500, "internal_error", True)


@each_write
async def test_a_timeout_is_not_retried_and_may_have_happened(
    store: FakeStore, settings: Any, write: str
) -> None:
    store.then(httpx2.ReadTimeout("slow"))

    error = await failure(store, settings, write)

    assert (error.code, error.maybe_applied) == (TIMEOUT, True)
    assert "may or may not have happened" in error.message


async def test_a_429_is_not_retried_even_with_a_short_wait(store: FakeStore, settings: Any) -> None:
    """Reads wait out a short Retry-After; a write leaves it to the caller."""
    store.then(json_reply(429, envelope("rate_limited", "Slow down."), {"Retry-After": "1"}))

    error = await failure(store, settings, "create_refund")

    assert (error.code, error.retry_after, error.maybe_applied) == ("rate_limited", 1, False)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "validation_error"),
        (403, "approval_required"),
        (409, "idempotency_conflict"),
        (422, "amount_exceeds_max"),
    ],
)
async def test_a_refusal_certainly_did_not_happen(
    store: FakeStore, settings: Any, status: int, code: str
) -> None:
    store.then(json_reply(status, envelope(code, "No.", max_refund_cents=3420)))

    error = await failure(store, settings, "create_refund")

    assert (error.status, error.code, error.maybe_applied) == (status, code, False)
    assert error.details == {"max_refund_cents": 3420}


async def test_a_request_that_never_left_did_not_happen(store: FakeStore, settings: Any) -> None:
    store.then(httpx2.ConnectError("refused"))

    error = await failure(store, settings, "create_refund")

    assert (error.code, error.maybe_applied) == (UNREACHABLE, False)


async def test_a_connection_lost_mid_request_may_have_happened(
    store: FakeStore, settings: Any
) -> None:
    store.then(httpx2.ReadError("connection reset"))

    error = await failure(store, settings, "create_refund")

    assert (error.code, error.maybe_applied) == (UNREACHABLE, True)


async def test_an_unreadable_success_happened(store: FakeStore, settings: Any) -> None:
    """The store said yes but the body is wrong (e.g. the `rename` fault): it did happen."""
    renamed = {**REFUND_OUT, "refund_ref": REFUND_OUT["refund_id"]}
    del renamed["refund_id"]
    store.then(json_reply(201, renamed))

    error = await failure(store, settings, "create_refund")

    assert (error.code, error.maybe_applied) == (BAD_RESPONSE, True)
    assert "refund_id" in error.message


async def test_reads_never_say_maybe_applied(store: FakeStore, settings: Any) -> None:
    store.then(*[json_reply(500, envelope("internal_error", "Boom."))] * 2)

    async with store.client(settings) as client:
        with pytest.raises(StoreError) as caught:
            await client.get_order(12)

    assert caught.value.maybe_applied is False


# ---- the caller's mistakes are caught before anything is sent ----------------------------------


@pytest.mark.parametrize("case_id", ["", "c" * (HEADER_MAX_LENGTH + 1)])
async def test_a_case_id_outside_the_specs_limits_is_refused(
    store: FakeStore, settings: Any, case_id: str
) -> None:
    async with store.client(settings) as client:
        with pytest.raises(ValueError, match="case_id"):
            await client.escalate_ticket(
                40, EscalateRequest(reason="r", summary="s"), case_id=case_id
            )
    assert store.requests == []


async def test_an_empty_idempotency_key_is_refused(store: FakeStore, settings: Any) -> None:
    async with store.client(settings) as client:
        with pytest.raises(ValueError, match="idempotency_key"):
            await client.cancel_order(12, case_id=CASE, idempotency_key="")
    assert store.requests == []


def test_a_request_body_refuses_what_the_store_would() -> None:
    with pytest.raises(ValueError):
        RefundCreate(order_item_id=31, amount_cents=0, reason=Reason.DAMAGED)
    with pytest.raises(ValueError):
        MessageCreate(body="   ")
    with pytest.raises(ValueError):
        RefundCreate.model_validate(
            {"order_item_id": 31, "amount_cents": 1, "reason": "damaged", "method": "store_credit"}
        )
