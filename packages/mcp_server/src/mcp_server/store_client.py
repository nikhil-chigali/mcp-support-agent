"""The MCP server's HTTP client for the store: its only way to reach it.

The boundary rule says `mcp_server` never imports `store`, so this module is written against
the store's published contract, `docs/openapi.json`, the way you would wrap a customer's API
you don't own. Each endpoint the client calls is declared once below (`Endpoint`), and
`test_store_contract.py` checks every declaration against the spec, so a store change that
breaks the client fails CI.

Every failure leaves as a `StoreError`, never as a raw `httpx2` or Pydantic exception:

- An error response carries the store's envelope: `code`, `message`, `details`, plus the HTTP
  status and `Retry-After`.
- A timeout, an unreachable store, or a body the client can't read (not the envelope, or a
  success missing a field we read) gets one of the client's own codes: `timeout`,
  `unreachable`, `bad_response`.

Reads are retried once, for a 429, a 500 or a timeout, and only when `Retry-After` asks for at
most `MAX_RETRY_WAIT_SECONDS`. A longer wait, or a second failure, is raised with
`retry_after` set, and the agent decides what to do. Writes (Phase 3) will not go through
this retry: repeating one safely needs its idempotency key.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Self

import httpx2
from pydantic import BaseModel, ValidationError

from mcp_server.settings import Settings
from mcp_server.store_models import (
    Customer,
    CustomerHistory,
    CustomerList,
    Eligibility,
    OrderDetail,
    OrderList,
    OrderStatus,
    OrderSummary,
    PolicyText,
    Reason,
    StoreModel,
)

MAX_RETRY_WAIT_SECONDS = 5
"""The longest `Retry-After` the client waits out itself; anything longer goes to the agent."""

RETRYABLE_STATUSES = frozenset({429, 500})

# The client's own error codes, for failures the store never described.
TIMEOUT = "timeout"
UNREACHABLE = "unreachable"
BAD_RESPONSE = "bad_response"


class StoreError(Exception):
    """A store call that failed, in one shape whatever went wrong.

    `code` is the store's error code (`not_found`, `rate_limited`, ...) or one of the client's
    own (`timeout`, `unreachable`, `bad_response`). `status` is the HTTP status, or None when
    no response arrived. `retry_after` is the wait in seconds the store asked for, if any.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int | None = None,
        details: Mapping[str, Any] | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = dict(details or {})
        self.retry_after = retry_after

    def __repr__(self) -> str:
        return f"StoreError({self.code!r}, {self.message!r}, status={self.status})"


@dataclass(frozen=True)
class Endpoint[M: StoreModel]:
    """One GET the client makes: the spec's path template, its 200 body, its query params."""

    path: str
    response: type[M]
    query: frozenset[str] = field(default_factory=frozenset)


FIND_CUSTOMERS = Endpoint("/v1/customers", CustomerList, frozenset({"email", "name"}))
GET_CUSTOMER = Endpoint("/v1/customers/{customer_id}", Customer)
GET_CUSTOMER_HISTORY = Endpoint("/v1/customers/{customer_id}/history", CustomerHistory)
LIST_ORDERS = Endpoint("/v1/orders", OrderList, frozenset({"customer_id", "status"}))
GET_ORDER = Endpoint("/v1/orders/{order_id}", OrderDetail)
CHECK_ELIGIBILITY = Endpoint(
    "/v1/order-items/{order_item_id}/eligibility", Eligibility, frozenset({"reason", "as_of"})
)
GET_REFUND_POLICY = Endpoint("/v1/policy/refunds", PolicyText)

ENDPOINTS: tuple[Endpoint[Any], ...] = (
    FIND_CUSTOMERS,
    GET_CUSTOMER,
    GET_CUSTOMER_HISTORY,
    LIST_ORDERS,
    GET_ORDER,
    CHECK_ELIGIBILITY,
    GET_REFUND_POLICY,
)


class _ErrorBody(BaseModel):
    code: str  # a str, not an enum: a code the store adds later still reads
    message: str
    details: dict[str, Any] = {}


class _ErrorEnvelope(BaseModel):
    error: _ErrorBody


type Sleep = Callable[[float], Awaitable[None]]


class StoreClient:
    """Async client for the store's read endpoints. Use it as an async context manager.

    `transport` and `sleep` are for tests: a `httpx2.MockTransport` in place of the network,
    and a sleep that records the wait instead of taking it.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._timeout = settings.store_timeout_seconds
        self._http = httpx2.AsyncClient(
            base_url=settings.store_url,
            headers={"X-API-Key": settings.store_api_key.get_secret_value()},
            timeout=httpx2.Timeout(settings.store_timeout_seconds),
            transport=transport,
        )
        self._sleep = sleep

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ---- customers -------------------------------------------------------------------------

    async def find_customers(
        self, *, email: str | None = None, name: str | None = None
    ) -> list[Customer]:
        """By email (exact, case-insensitive) or by name (partial). Send exactly one.

        No match is an empty list, not an error.
        """
        found = await self._get(FIND_CUSTOMERS, query={"email": email, "name": name})
        return found.customers

    async def get_customer(self, customer_id: int) -> Customer:
        return await self._get(GET_CUSTOMER, customer_id=customer_id)

    async def get_customer_history(self, customer_id: int) -> CustomerHistory:
        return await self._get(GET_CUSTOMER_HISTORY, customer_id=customer_id)

    # ---- orders ----------------------------------------------------------------------------

    async def list_orders(
        self, customer_id: int, *, status: OrderStatus | None = None
    ) -> list[OrderSummary]:
        """A customer's orders, newest first."""
        found = await self._get(LIST_ORDERS, query={"customer_id": customer_id, "status": status})
        return found.orders

    async def get_order(self, order_id: int) -> OrderDetail:
        return await self._get(GET_ORDER, order_id=order_id)

    async def check_eligibility(
        self, order_item_id: int, reason: Reason, *, as_of: date | None = None
    ) -> Eligibility:
        """The store's verdict for one order line; `as_of` defaults to the store's today."""
        return await self._get(
            CHECK_ELIGIBILITY,
            query={"reason": reason, "as_of": as_of},
            order_item_id=order_item_id,
        )

    # ---- policy ----------------------------------------------------------------------------

    async def get_refund_policy(self) -> str:
        """The customer-facing refund policy, as Markdown."""
        return (await self._get(GET_REFUND_POLICY)).markdown

    # ---- plumbing --------------------------------------------------------------------------

    async def _get[M: StoreModel](
        self,
        endpoint: Endpoint[M],
        *,
        query: Mapping[str, object] | None = None,
        **path_params: int,
    ) -> M:
        query = query or {}
        if unknown := set(query) - endpoint.query:
            raise ValueError(f"{endpoint.path} declares no query parameter {sorted(unknown)}")
        url = endpoint.path.format(**path_params)
        # Enums and dates render as their values: StrEnum's str() is the value, date's is ISO.
        params = {name: str(value) for name, value in query.items() if value is not None}
        response = await self._send(url, params)
        try:
            return endpoint.response.model_validate_json(response.content)
        except ValidationError as e:
            raise StoreError(
                BAD_RESPONSE,
                f"The store's answer to GET {url} is missing or has wrong fields: "
                + "; ".join(_describe(err) for err in e.errors()),
                status=response.status_code,
            ) from None

    async def _send(self, url: str, params: Mapping[str, str]) -> httpx2.Response:
        """GET with at most one retry; returns a 2xx response or raises `StoreError`."""
        for attempt in (1, 2):
            try:
                response = await self._http.get(url, params=params)
            except httpx2.TimeoutException:
                error = StoreError(
                    TIMEOUT, f"The store did not answer GET {url} within {self._timeout:g}s."
                )
            except httpx2.TransportError as e:
                # Not retried: a store that refused the connection won't be up a moment later.
                raise StoreError(
                    UNREACHABLE, f"Could not reach the store at {self._http.base_url}: {e}"
                ) from e
            else:
                if response.is_success:
                    return response
                error = _error_from(response)
            if attempt == 2 or not _worth_retrying(error):
                raise error
            await self._sleep(error.retry_after or 0)
        raise AssertionError("unreachable: the loop returns or raises")


def _worth_retrying(error: StoreError) -> bool:
    if error.code != TIMEOUT and error.status not in RETRYABLE_STATUSES:
        return False
    return error.retry_after is None or error.retry_after <= MAX_RETRY_WAIT_SECONDS


def _error_from(response: httpx2.Response) -> StoreError:
    """Turn an error response into a `StoreError`, from its envelope when it has one."""
    retry_after = _retry_after(response)
    try:
        body = _ErrorEnvelope.model_validate_json(response.content).error
    except ValidationError:
        return StoreError(
            BAD_RESPONSE,
            f"The store answered {response.status_code} without its error envelope.",
            status=response.status_code,
            retry_after=retry_after,
        )
    return StoreError(
        body.code,
        body.message,
        status=response.status_code,
        details=body.details,
        retry_after=retry_after,
    )


def _retry_after(response: httpx2.Response) -> int | None:
    """`Retry-After` in seconds. The store sends whole seconds; an HTTP date is ignored."""
    value = response.headers.get("Retry-After")
    if value is None or not value.strip().isdigit():
        return None
    return int(value)


def _describe(err: Any) -> str:
    where = ".".join(str(part) for part in err["loc"]) or "body"
    return f"{where}: {err['msg']}"
