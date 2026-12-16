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
`retry_after` set, and the agent decides what to do.

Writes are never retried, whatever fails. A write that got no answer, or a 5xx, may still have
happened: the store can commit and then lose the response. The client can't know, so it says
so (`StoreError.maybe_applied`) and leaves the decision to the caller, which can repeat the
write with the same `Idempotency-Key`: the store then replays the first result instead of
writing twice (`Written.replayed`). Every write is sent with `X-Case-Id`, and the writes the
spec declares idempotent with an `Idempotency-Key`; the caller supplies both, since only the
MCP server knows the case.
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
    CancelOut,
    CancelRequest,
    Customer,
    CustomerHistory,
    CustomerList,
    Eligibility,
    EscalateRequest,
    MessageCreate,
    OrderDetail,
    OrderList,
    OrderStatus,
    OrderSummary,
    PolicyText,
    Reason,
    RefundCreate,
    RefundOut,
    ReplacementCreate,
    ReplacementOut,
    StoreModel,
    StoreRequest,
    TicketDetail,
    TicketMessage,
)

MAX_RETRY_WAIT_SECONDS = 5
"""The longest `Retry-After` the client waits out itself; anything longer goes to the agent."""

RETRYABLE_STATUSES = frozenset({429, 500})

HEADER_MAX_LENGTH = 200
"""The spec's limit on `X-Case-Id` and `Idempotency-Key` (both at least one character)."""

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
        maybe_applied: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = dict(details or {})
        self.retry_after = retry_after
        self.maybe_applied = maybe_applied
        """For a write: the store may have done it even though the call failed (no answer, a
        5xx, or a success we couldn't read). Repeating it with the same idempotency key is
        the way to find out. Always False for a read, and for a refusal (4xx)."""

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
GET_TICKET = Endpoint("/v1/tickets/{ticket_id}", TicketDetail)

ENDPOINTS: tuple[Endpoint[Any], ...] = (
    FIND_CUSTOMERS,
    GET_CUSTOMER,
    GET_CUSTOMER_HISTORY,
    LIST_ORDERS,
    GET_ORDER,
    CHECK_ELIGIBILITY,
    GET_REFUND_POLICY,
    GET_TICKET,
)


@dataclass(frozen=True)
class WriteEndpoint[B: StoreRequest, M: StoreModel]:
    """One POST the client makes: the spec's path template, its body, its success status and
    body, and whether the spec requires an `Idempotency-Key` (every write needs `X-Case-Id`)."""

    path: str
    request: type[B]
    response: type[M]
    status: int
    idempotent: bool


CREATE_REFUND = WriteEndpoint("/v1/refunds", RefundCreate, RefundOut, 201, idempotent=True)
CANCEL_ORDER = WriteEndpoint(
    "/v1/orders/{order_id}/cancel", CancelRequest, CancelOut, 200, idempotent=True
)
CREATE_REPLACEMENT = WriteEndpoint(
    "/v1/replacements", ReplacementCreate, ReplacementOut, 201, idempotent=True
)
POST_MESSAGE = WriteEndpoint(
    "/v1/tickets/{ticket_id}/messages", MessageCreate, TicketMessage, 201, idempotent=True
)
ESCALATE_TICKET = WriteEndpoint(
    "/v1/tickets/{ticket_id}/escalate", EscalateRequest, TicketDetail, 200, idempotent=False
)

WRITE_ENDPOINTS: tuple[WriteEndpoint[Any, Any], ...] = (
    CREATE_REFUND,
    CANCEL_ORDER,
    CREATE_REPLACEMENT,
    POST_MESSAGE,
    ESCALATE_TICKET,
)


@dataclass(frozen=True)
class Written[M: StoreModel]:
    """A write's result. `replayed` means the store had already done this write under the same
    idempotency key and sent back the first result (`Idempotent-Replayed: true`): nothing new
    happened this time."""

    value: M
    replayed: bool


class _ErrorBody(BaseModel):
    code: str  # a str, not an enum: a code the store adds later still reads
    message: str
    details: dict[str, Any] = {}


class _ErrorEnvelope(BaseModel):
    error: _ErrorBody


type Sleep = Callable[[float], Awaitable[None]]


class StoreClient:
    """Async client for the store. Use it as an async context manager.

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

    # ---- tickets ---------------------------------------------------------------------------

    async def get_ticket(self, ticket_id: int) -> TicketDetail:
        """One ticket with its whole thread, oldest message first."""
        return await self._get(GET_TICKET, ticket_id=ticket_id)

    # ---- writes (never retried; see the module docstring) -----------------------------------

    async def create_refund(
        self, body: RefundCreate, *, case_id: str, idempotency_key: str
    ) -> Written[RefundOut]:
        """Refund one order line. The store decides the rule and method, and may refuse."""
        return await self._post(
            CREATE_REFUND, body, case_id=case_id, idempotency_key=idempotency_key
        )

    async def cancel_order(
        self,
        order_id: int,
        body: CancelRequest | None = None,
        *,
        case_id: str,
        idempotency_key: str,
    ) -> Written[CancelOut]:
        """Cancel an order that hasn't shipped (R1), refunding what was paid."""
        return await self._post(
            CANCEL_ORDER,
            body or CancelRequest(),
            case_id=case_id,
            idempotency_key=idempotency_key,
            order_id=order_id,
        )

    async def create_replacement(
        self, body: ReplacementCreate, *, case_id: str, idempotency_key: str
    ) -> Written[ReplacementOut]:
        return await self._post(
            CREATE_REPLACEMENT, body, case_id=case_id, idempotency_key=idempotency_key
        )

    async def post_message(
        self, ticket_id: int, body: MessageCreate, *, case_id: str, idempotency_key: str
    ) -> Written[TicketMessage]:
        """Reply to the customer on a ticket."""
        return await self._post(
            POST_MESSAGE,
            body,
            case_id=case_id,
            idempotency_key=idempotency_key,
            ticket_id=ticket_id,
        )

    async def escalate_ticket(
        self, ticket_id: int, body: EscalateRequest, *, case_id: str
    ) -> Written[TicketDetail]:
        """Hand a ticket to a person. Repeating it with the same body changes nothing."""
        return await self._post(
            ESCALATE_TICKET, body, case_id=case_id, idempotency_key=None, ticket_id=ticket_id
        )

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

    async def _post[B: StoreRequest, M: StoreModel](
        self,
        endpoint: WriteEndpoint[B, M],
        body: B,
        *,
        case_id: str,
        idempotency_key: str | None,
        **path_params: int,
    ) -> Written[M]:
        """POST once. Returns the result, or raises `StoreError` (`maybe_applied` when the
        write may have happened anyway)."""
        if not isinstance(body, endpoint.request):
            raise TypeError(f"{endpoint.path} takes a {endpoint.request.__name__} body")
        if (idempotency_key is not None) != endpoint.idempotent:
            needs = "needs" if endpoint.idempotent else "takes no"
            raise ValueError(f"POST {endpoint.path} {needs} an idempotency key")
        headers = {"X-Case-Id": _header("case_id", case_id)}
        if idempotency_key is not None:
            headers["Idempotency-Key"] = _header("idempotency_key", idempotency_key)
        url = endpoint.path.format(**path_params)
        content = body.model_dump_json(exclude_none=True)

        try:
            response = await self._http.post(
                url, content=content, headers={**headers, "Content-Type": "application/json"}
            )
        except (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout) as e:
            # The request never left: the write certainly didn't happen.
            raise StoreError(
                UNREACHABLE, f"Could not reach the store at {self._http.base_url}: {e}"
            ) from e
        except httpx2.TimeoutException:
            raise StoreError(
                TIMEOUT,
                f"The store did not answer POST {url} within {self._timeout:g}s. "
                "The write may or may not have happened.",
                maybe_applied=True,
            ) from None
        except httpx2.TransportError as e:
            raise StoreError(
                UNREACHABLE,
                f"The connection to the store failed during POST {url}: {e}. "
                "The write may or may not have happened.",
                maybe_applied=True,
            ) from e

        if not response.is_success:
            error = _error_from(response)
            # A refusal (4xx, a 429 included) is decided before anything is written; a 5xx
            # can come after the store committed.
            error.maybe_applied = response.status_code >= 500
            raise error
        try:
            value = endpoint.response.model_validate_json(response.content)
        except ValidationError as e:
            raise StoreError(
                BAD_RESPONSE,
                f"POST {url} succeeded ({response.status_code}), but the store's answer is "
                "missing or has wrong fields: " + "; ".join(_describe(err) for err in e.errors()),
                status=response.status_code,
                maybe_applied=True,
            ) from None
        return Written(value, replayed=response.headers.get("Idempotent-Replayed") == "true")


def _header(name: str, value: str) -> str:
    if not 1 <= len(value) <= HEADER_MAX_LENGTH:
        raise ValueError(f"{name} must be 1 to {HEADER_MAX_LENGTH} characters, got {len(value)}")
    return value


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
