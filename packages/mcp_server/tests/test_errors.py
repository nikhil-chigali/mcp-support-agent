"""Every error the model can meet comes with a next step, filled with the store's numbers.

The table in `errors.py` must cover every `ErrorCode` the store publishes, plus the client's
own codes; the samples below carry the details each store refusal really sends.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from mcp_server.errors import NEXT_STEPS, NextStep, tool_message
from mcp_server.store_client import BAD_RESPONSE, TIMEOUT, UNREACHABLE, StoreError

SPEC_PATH = Path(__file__).parents[3] / "docs" / "openapi.json"
CLIENT_CODES = {TIMEOUT, UNREACHABLE, BAD_RESPONSE}


def spec_error_codes() -> set[str]:
    spec = json.loads(SPEC_PATH.read_text())
    return set(spec["components"]["schemas"]["ErrorCode"]["enum"])


def test_every_published_code_and_client_code_has_a_next_step() -> None:
    assert set(NEXT_STEPS) == spec_error_codes() | CLIENT_CODES


# What each refusal sends (from the store's raise sites), and what the step must then say.
SAMPLES: dict[str, tuple[dict[str, Any], str]] = {
    "validation_error": ({}, "Fix the arguments"),
    "not_found": ({"order_id": 9}, "Check the id"),
    "idempotency_conflict": ({"first_used_for": "POST /v1/refunds"}, "get_order shows"),
    "not_eligible": ({"rule": "R6"}, "No remedy applies (R6)."),
    "amount_exceeds_max": (
        {"amount_cents": 4999, "max_refund_cents": 3800},
        "Refund at most 3800 cents",
    ),
    "remedy_not_allowed": (
        {"rule": "R2", "remedies": ["refund", "store_credit"]},
        "allowed here: refund, store_credit.",
    ),
    "approval_required": (
        {"order_refunded_cents": 0, "amount_cents": 25000, "threshold_cents": 20000},
        "over 20000 cents need a manager",
    ),
    "already_refunded": ({"rule": "R8"}, "Nothing is left to refund"),
    "already_replaced": ({"rule": "R9", "replacement_id": 7}, "(replacement 7)"),
    "order_not_cancellable": ({"status": "shipped"}, "The order is shipped"),
    "invalid_ticket_state": (
        {"ticket_id": 40, "status": "escalated", "action": "message"},
        "The ticket is escalated",
    ),
    "rate_limited": ({}, "wait, then call once more"),
    "internal": ({}, "Try once more"),
    "unauthorized": ({}, "setup problem"),
    TIMEOUT: ({}, "didn't answer in time"),
    UNREACHABLE: ({}, "Nothing reached the store"),
    BAD_RESPONSE: ({}, "couldn't be read"),
}


def test_every_code_has_a_sample() -> None:
    assert set(SAMPLES) == set(NEXT_STEPS)


@pytest.mark.parametrize("code", sorted(SAMPLES))
def test_the_step_is_filled_with_the_stores_details(code: str) -> None:
    details, expected = SAMPLES[code]

    message = tool_message(StoreError(code, "The store's message.", details=details))

    assert f"(store error: {code}) Next: " in message
    assert expected in message
    assert "{" not in message


@pytest.mark.parametrize("code", sorted(c for c, s in NEXT_STEPS.items() if s.fields()))
def test_a_step_still_reads_when_its_details_are_missing(code: str) -> None:
    """The store's details can change; a missing one must never leave a gap or a brace."""
    message = tool_message(StoreError(code, "The store's message.", details={}))

    assert message.endswith(NEXT_STEPS[code].without_details or "")
    assert "{" not in message


def test_a_null_detail_counts_as_missing() -> None:
    """`not_eligible` sends `rule: null` when no rule applies at all."""
    message = tool_message(StoreError("not_eligible", "Past every window.", details={"rule": None}))

    assert "()" not in message
    assert "No remedy applies. Don't retry" in message


def test_a_step_that_uses_details_must_say_what_to_do_without_them() -> None:
    with pytest.raises(ValueError, match="without_details"):
        NextStep("Refund at most {max_refund_cents} cents.")


def test_the_tools_own_not_found_hint_replaces_the_generic_step() -> None:
    error = StoreError("not_found", "No order with id 9.", details={"order_id": 9})

    message = tool_message(error, not_found="Check the order_id: list_orders gives it.")

    assert message.endswith("Next: Check the order_id: list_orders gives it.")
    assert "find_customer, list_orders or get_order" not in message


def test_a_write_that_may_have_happened_says_retrying_is_safe_after_the_step() -> None:
    error = StoreError("internal", "Internal error.", status=500, maybe_applied=True)

    message = tool_message(error)

    assert "Next: The store failed. Try once more" in message
    assert message.endswith("the result says whether it had already happened.")


def test_an_unknown_code_still_reads() -> None:
    """A code the table doesn't know (a newer store) keeps the store's message, no step."""
    message = tool_message(StoreError("brand_new", "Something new."))

    assert message == "Something new. (store error: brand_new)"
