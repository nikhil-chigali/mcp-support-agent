"""StoreClient against a store faked at the transport (`conftest.FakeStore`).

Every method meets every failure the acceptance criteria name (a 404 envelope, a 401, a 429
with `Retry-After`, a 500 that isn't JSON), then the retry rules and the field rules are
pinned down one at a time.
"""

from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

import httpx2
import pytest

from mcp_server.store_client import (
    BAD_RESPONSE,
    MAX_RETRY_WAIT_SECONDS,
    TIMEOUT,
    UNREACHABLE,
    StoreClient,
    StoreError,
)
from mcp_server.store_models import (
    Customer,
    CustomerHistory,
    Eligibility,
    OrderDetail,
    OrderStatus,
    OrderSummary,
    Reason,
)

from .conftest import (
    CUSTOMER,
    ELIGIBILITY,
    ORDER_DETAIL,
    TEST_KEY,
    FakeStore,
    envelope,
    json_reply,
)

pytestmark = pytest.mark.anyio

type Call = Callable[[StoreClient], Awaitable[Any]]

# Each client method: how to call it, the request it must make, and what it returns.
METHODS: dict[str, tuple[Call, str, dict[str, str], type]] = {
    "find_customers": (
        lambda c: c.find_customers(email="JANE@example.com"),
        "/v1/customers",
        {"email": "JANE@example.com"},
        list,
    ),
    "get_customer": (lambda c: c.get_customer(7), "/v1/customers/7", {}, Customer),
    "get_customer_history": (
        lambda c: c.get_customer_history(7),
        "/v1/customers/7/history",
        {},
        CustomerHistory,
    ),
    "list_orders": (
        lambda c: c.list_orders(7, status=OrderStatus.DELIVERED),
        "/v1/orders",
        {"customer_id": "7", "status": "delivered"},
        list,
    ),
    "get_order": (lambda c: c.get_order(12), "/v1/orders/12", {}, OrderDetail),
    "check_eligibility": (
        lambda c: c.check_eligibility(31, Reason.DAMAGED, as_of=date(2026, 5, 20)),
        "/v1/order-items/31/eligibility",
        {"reason": "damaged", "as_of": "2026-05-20"},
        Eligibility,
    ),
    "get_refund_policy": (lambda c: c.get_refund_policy(), "/v1/policy/refunds", {}, str),
}
each_method = pytest.mark.parametrize("method", METHODS)


async def call(store: FakeStore, settings: Any, method: str) -> Any:
    run = METHODS[method][0]
    async with store.client(settings) as client:
        return await run(client)


async def failure(store: FakeStore, settings: Any, method: str) -> StoreError:
    with pytest.raises(StoreError) as caught:
        await call(store, settings, method)
    return caught.value


# ---- every method, every case the acceptance criteria name ----------------------------------


@each_method
async def test_success_sends_the_declared_request(
    store: FakeStore, settings: Any, method: str
) -> None:
    _, path, params, returns = METHODS[method]

    result = await call(store, settings, method)

    [request] = store.requests
    assert request.method == "GET"
    assert request.url.path == path
    assert dict(request.url.params) == params
    assert request.headers["X-API-Key"] == TEST_KEY
    assert isinstance(result, returns)


@each_method
async def test_404_envelope_becomes_a_store_error(
    store: FakeStore, settings: Any, method: str
) -> None:
    store.then(json_reply(404, envelope("not_found", "Order 12 not found.", order_id=12)))

    error = await failure(store, settings, method)

    assert (error.status, error.code, error.message) == (404, "not_found", "Order 12 not found.")
    assert error.details == {"order_id": 12}
    assert len(store.requests) == 1  # a 404 is an answer, not a hiccup: no retry


@each_method
async def test_401_is_not_retried(store: FakeStore, settings: Any, method: str) -> None:
    store.then(json_reply(401, envelope("unauthorized", "Missing or invalid API key.")))

    error = await failure(store, settings, method)

    assert (error.status, error.code) == (401, "unauthorized")
    assert len(store.requests) == 1


@each_method
async def test_429_with_a_short_retry_after_is_waited_out_once(
    store: FakeStore, settings: Any, method: str
) -> None:
    store.then(
        json_reply(429, envelope("rate_limited", "Too many requests."), {"Retry-After": "2"})
    )

    result = await call(store, settings, method)

    assert isinstance(result, METHODS[method][3])
    assert len(store.requests) == 2
    assert store.waits == [2]


@each_method
async def test_500_that_is_not_json_is_retried_then_raised(
    store: FakeStore, settings: Any, method: str
) -> None:
    store.then(httpx2.Response(500, text="Internal Server Error"))
    store.then(httpx2.Response(500, text="Internal Server Error"))

    error = await failure(store, settings, method)

    assert (error.status, error.code) == (500, BAD_RESPONSE)
    assert len(store.requests) == 2
    assert store.waits == [0]


# ---- retry rules ------------------------------------------------------------------------------


async def test_a_long_retry_after_goes_to_the_caller(store: FakeStore, settings: Any) -> None:
    wait = MAX_RETRY_WAIT_SECONDS + 1
    store.then(
        json_reply(
            429,
            envelope("rate_limited", "Slow down.", retry_after_seconds=wait),
            {"Retry-After": str(wait)},
        )
    )

    error = await failure(store, settings, "get_order")

    assert (error.code, error.retry_after) == ("rate_limited", wait)
    assert len(store.requests) == 1
    assert store.waits == []


async def test_the_longest_wait_the_client_takes_itself(store: FakeStore, settings: Any) -> None:
    store.then(
        json_reply(
            429,
            envelope("rate_limited", "Slow down."),
            {"Retry-After": str(MAX_RETRY_WAIT_SECONDS)},
        )
    )

    await call(store, settings, "get_order")

    assert store.waits == [MAX_RETRY_WAIT_SECONDS]


async def test_only_one_retry(store: FakeStore, settings: Any) -> None:
    limited = json_reply(429, envelope("rate_limited", "Slow down."), {"Retry-After": "1"})
    store.then(limited, limited, limited)

    error = await failure(store, settings, "get_order")

    assert (error.code, error.retry_after) == ("rate_limited", 1)
    assert len(store.requests) == 2


async def test_a_500_envelope_is_retried(store: FakeStore, settings: Any) -> None:
    store.then(json_reply(500, envelope("internal", "Internal error.")))

    order = await call(store, settings, "get_order")

    assert order.id == ORDER_DETAIL["id"]
    assert len(store.requests) == 2


async def test_a_timeout_is_retried_once_then_raised(store: FakeStore, settings: Any) -> None:
    store.then(httpx2.ReadTimeout("slow"), httpx2.ReadTimeout("slow"))

    error = await failure(store, settings, "get_order")

    assert (error.code, error.status) == (TIMEOUT, None)
    assert len(store.requests) == 2


async def test_a_timeout_then_success(store: FakeStore, settings: Any) -> None:
    store.then(httpx2.ConnectTimeout("slow"))

    order = await call(store, settings, "get_order")

    assert order.id == ORDER_DETAIL["id"]


async def test_an_unreachable_store_is_not_retried(store: FakeStore, settings: Any) -> None:
    store.then(httpx2.ConnectError("Connection refused"))

    error = await failure(store, settings, "get_order")

    assert (error.code, error.status) == (UNREACHABLE, None)
    assert error.message == "Could not reach the store at http://store.test: Connection refused"
    assert len(store.requests) == 1


@pytest.mark.parametrize("status", [400, 422, 409])
async def test_other_errors_are_not_retried(store: FakeStore, settings: Any, status: int) -> None:
    store.then(json_reply(status, envelope("validation_error", "Bad input.")))

    await failure(store, settings, "find_customers")

    assert len(store.requests) == 1


# ---- field rules ------------------------------------------------------------------------------


async def test_a_renamed_field_fails_loudly(store: FakeStore, settings: Any) -> None:
    """The store's `rename` fault: a field we read arrives under another name."""
    body = dict(ELIGIBILITY)
    body["max_refund"] = body.pop("max_refund_cents")
    store.then(json_reply(200, body))

    error = await failure(store, settings, "check_eligibility")

    assert (error.code, error.status) == (BAD_RESPONSE, 200)
    assert "max_refund_cents" in error.message
    assert len(store.requests) == 1  # renames hit every response: a retry can't help


async def test_a_wrongly_typed_field_fails_loudly(store: FakeStore, settings: Any) -> None:
    store.then(json_reply(200, {**ELIGIBILITY, "max_refund_cents": "49.99"}))

    error = await failure(store, settings, "check_eligibility")

    assert error.code == BAD_RESPONSE


async def test_a_field_the_store_adds_is_ignored(store: FakeStore, settings: Any) -> None:
    store.then(json_reply(200, {**CUSTOMER, "loyalty_tier": "gold"}))

    customer = await call(store, settings, "get_customer")

    assert customer == Customer.model_validate(CUSTOMER)


async def test_a_nested_field_names_its_path(store: FakeStore, settings: Any) -> None:
    detail = {**ORDER_DETAIL, "items": [{k: v for k, v in ORDER_DETAIL["items"][0].items()}]}
    del detail["items"][0]["paid_cents"]
    store.then(json_reply(200, detail))

    error = await failure(store, settings, "get_order")

    assert "items.0.paid_cents" in error.message


# ---- request building -------------------------------------------------------------------------


async def test_unset_query_parameters_are_not_sent(store: FakeStore, settings: Any) -> None:
    async with store.client(settings) as client:
        orders = await client.list_orders(7)
        await client.check_eligibility(31, Reason.CHANGED_MIND)

    assert all(isinstance(o, OrderSummary) for o in orders)
    assert dict(store.requests[0].url.params) == {"customer_id": "7"}
    assert dict(store.requests[1].url.params) == {"reason": "changed_mind"}


async def test_an_undeclared_query_parameter_is_a_bug(store: FakeStore, settings: Any) -> None:
    from mcp_server.store_client import GET_ORDER

    async with store.client(settings) as client:
        with pytest.raises(ValueError, match="declares no query parameter"):
            await client._get(GET_ORDER, query={"expand": "all"}, order_id=12)

    assert store.requests == []


async def test_error_without_retry_after_header_has_none(store: FakeStore, settings: Any) -> None:
    store.then(json_reply(404, envelope("not_found", "No such customer.")))

    error = await failure(store, settings, "get_customer")

    assert error.retry_after is None
