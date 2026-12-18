"""The error contract: every code the API can return, its HTTP status, and the envelope.

Every error body has the same shape, ``{"error": {"code", "message", "details"}}``,
and the MCP server maps ``code`` one-to-one to its ``isError`` messages. So the
codes are an API: add one here and in the Store design table together, never
rename one.
"""

from collections import defaultdict
from enum import StrEnum
from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field


class ErrorCode(StrEnum):
    VALIDATION_ERROR = "validation_error"
    UNAUTHORIZED = "unauthorized"
    APPROVAL_REQUIRED = "approval_required"
    NOT_FOUND = "not_found"
    ALREADY_REFUNDED = "already_refunded"
    ALREADY_REPLACED = "already_replaced"
    ORDER_NOT_CANCELLABLE = "order_not_cancellable"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    INVALID_TICKET_STATE = "invalid_ticket_state"
    NOT_ELIGIBLE = "not_eligible"
    AMOUNT_EXCEEDS_MAX = "amount_exceeds_max"
    REMEDY_NOT_ALLOWED = "remedy_not_allowed"
    RATE_LIMITED = "rate_limited"
    INTERNAL = "internal"


# HTTP status and one-line meaning per code, as in the Store design error table.
ERRORS: dict[ErrorCode, tuple[int, str]] = {
    ErrorCode.VALIDATION_ERROR: (400, "Bad or missing fields"),
    ErrorCode.UNAUTHORIZED: (401, "Missing or unknown API key"),
    ErrorCode.APPROVAL_REQUIRED: (
        403,
        "The refund takes the order's total refunded over $200 and has no approved_by (R7)",
    ),
    ErrorCode.NOT_FOUND: (404, "Unknown id"),
    ErrorCode.ALREADY_REFUNDED: (409, "The item is fully refunded (R8)"),
    ErrorCode.ALREADY_REPLACED: (
        409,
        "The item was already replaced, so it gets no refund or second replacement (R9)",
    ),
    ErrorCode.ORDER_NOT_CANCELLABLE: (409, "The order has already shipped"),
    ErrorCode.IDEMPOTENCY_CONFLICT: (409, "Idempotency-Key reused with a different body"),
    ErrorCode.INVALID_TICKET_STATE: (
        409,
        "The ticket's status doesn't allow that action; see details.status and .action",
    ),
    ErrorCode.NOT_ELIGIBLE: (422, "No rule allows it (R6); details.rule names why"),
    ErrorCode.AMOUNT_EXCEEDS_MAX: (422, "Amount above the rule's maximum"),
    ErrorCode.REMEDY_NOT_ALLOWED: (422, "That remedy isn't allowed under the rule that applies"),
    ErrorCode.RATE_LIMITED: (429, "Too many requests; wait for Retry-After seconds"),
    ErrorCode.INTERNAL: (500, "Fault injection or a bug"),
}


def status_for(code: ErrorCode) -> int:
    return ERRORS[code][0]


class ErrorBody(BaseModel):
    code: ErrorCode
    message: str = Field(description="Readable by a person; safe to show the agent.")
    details: dict[str, Any] = Field(
        default_factory=dict,
        description="Machine-readable context, e.g. rule and max_refund_cents.",
    )


class ErrorEnvelope(BaseModel):
    error: ErrorBody


def envelope(code: ErrorCode, message: str, details: dict[str, Any] | None = None) -> JSONResponse:
    """The error response itself: the code's HTTP status and the envelope body."""
    body = {"error": {"code": code, "message": message, "details": details or {}}}
    return JSONResponse(status_code=status_for(code), content=jsonable_encoder(body))


class ApiError(Exception):
    """Raised by handlers for a non-policy error; the app turns it into the envelope.

    Policy refusals raise ``store.policy.PolicyError`` instead; both carry a code
    from ``ErrorCode`` and render the same way.
    """

    def __init__(self, code: ErrorCode, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def error_responses(*codes: ErrorCode) -> dict[int | str, dict[str, Any]]:
    """OpenAPI ``responses=`` for these codes, grouped by HTTP status.

    Several codes share a status (three 409s, three 422s), so each status gets one
    entry with the envelope schema and a named example per code. A client reading
    the spec sees exactly which codes each endpoint can return.
    """
    by_status: dict[int, list[ErrorCode]] = defaultdict(list)
    for code in codes:
        by_status[status_for(code)].append(code)

    responses: dict[int | str, dict[str, Any]] = {}
    for status, status_codes in sorted(by_status.items()):
        responses[status] = {
            "model": ErrorEnvelope,
            "description": "; ".join(f"`{c}`: {ERRORS[c][1]}" for c in status_codes),
            "content": {
                "application/json": {
                    "examples": {
                        c.value: {
                            "summary": ERRORS[c][1],
                            "value": {"error": {"code": c, "message": ERRORS[c][1], "details": {}}},
                        }
                        for c in status_codes
                    }
                }
            },
        }
    return responses


# Every /v1 route can fail these ways, whatever it does.
COMMON_ERRORS = (
    ErrorCode.VALIDATION_ERROR,
    ErrorCode.UNAUTHORIZED,
    ErrorCode.RATE_LIMITED,
    ErrorCode.INTERNAL,
)
