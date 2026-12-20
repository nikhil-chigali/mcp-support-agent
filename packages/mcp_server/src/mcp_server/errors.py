"""Store failures as tool errors the model can read, each with what to do next.

The SDK puts a `ToolError`'s message in the result (`isError: true`) for the model to read.
Any other exception reaches the model as just "Error executing tool <name>", so every tool
wraps its store calls in `store_errors()`.

A message is the store's own, plus the store's details (the numbers behind a refusal, e.g.
`max_refund_cents`), plus a retry hint when the store gave one, plus the next step for its
code (`NEXT_STEPS`: one per store error code and per client code). For an unknown id, the
calling tool's hint (which id to check, and which tool finds it) is the next step. A write
that may have happened anyway says so, and that repeating it is safe.
"""

import string
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from mcp_server.store_client import BAD_RESPONSE, TIMEOUT, UNREACHABLE, StoreError

NOT_FOUND = "not_found"

HIDDEN_DETAILS = frozenset({"errors", "idempotency_key"})
"""Details not listed as `name=value`: `errors` is rendered on its own, and the key is the
server's business (the model can't set it, so showing it would only invite it to try)."""

MAYBE_APPLIED = (
    " The store may have done this anyway. Calling this tool again with exactly the same "
    "arguments is safe: a repeat is recognised and done only once, and the result says "
    "whether it had already happened."
)


@dataclass(frozen=True)
class NextStep:
    """What the model should do after an error. `text` may name store details in braces
    (`{max_refund_cents}`); when one is missing, `without_details` is used instead."""

    text: str
    without_details: str | None = None

    def __post_init__(self) -> None:
        if self.fields() and self.without_details is None:
            raise ValueError(f"a step that uses details needs without_details: {self.text!r}")

    def fields(self) -> set[str]:
        return {name for _, name, _, _ in string.Formatter().parse(self.text) if name}

    def render(self, details: Mapping[str, Any]) -> str:
        values = {
            name: ", ".join(map(str, value)) if isinstance(value, list) else value
            for name, value in details.items()
            if value is not None
        }
        if self.fields() <= values.keys():
            return self.text.format_map(values)
        assert self.without_details is not None  # checked in __post_init__
        return self.without_details


ESCALATE_IF_AGAIN = "Try once more; if it fails again, escalate_ticket so a person takes over."
STORE_DOWN = (
    "escalate_ticket needs the store too: if it fails as well, stop and report that the "
    "store can't be reached."
)

NEXT_STEPS: dict[str, NextStep] = {
    # Bad call
    "validation_error": NextStep(
        "Fix the arguments named above and call again; don't repeat the same call."
    ),
    NOT_FOUND: NextStep(
        "Check the id: take it from find_customer, list_orders or get_order, never a guess."
    ),
    "idempotency_conflict": NextStep(
        "This action was already done in this case with other details (such as a different "
        "reason), so it wasn't done again. Don't retry it with changes: get_order shows what "
        "was done."
    ),
    # Policy said no
    "not_eligible": NextStep(
        "No remedy applies ({rule}). Don't retry or try another remedy for the same item: "
        "explain the policy to the customer, or escalate_ticket if a person should decide.",
        "No remedy applies. Don't retry or try another remedy for the same item: explain the "
        "policy to the customer, or escalate_ticket if a person should decide.",
    ),
    "amount_exceeds_max": NextStep(
        "Refund at most {max_refund_cents} cents for this item, or escalate_ticket if the "
        "customer is owed more.",
        "Refund less (check_refund_eligibility gives max_refund_cents), or escalate_ticket if "
        "the customer is owed more.",
    ),
    "remedy_not_allowed": NextStep(
        "Use a remedy that is allowed here: {remedies}.",
        "Use a remedy that check_refund_eligibility lists for this item.",
    ),
    "approval_required": NextStep(
        "Refunds that take an order over {threshold_cents} cents need a manager, and this "
        "server can't ask one yet: don't retry; escalate_ticket so a person decides.",
        "This needs a manager, and this server can't ask one yet: don't retry; "
        "escalate_ticket so a person decides.",
    ),
    # Already done
    "already_refunded": NextStep(
        "Nothing is left to refund on this item: don't retry. Tell the customer it was "
        "already refunded (get_order shows the refunds)."
    ),
    "already_replaced": NextStep(
        "This item already had its one remedy (replacement {replacement_id}): don't retry. "
        "If the replacement is faulty too, escalate_ticket.",
        "This item already had its one remedy, a replacement: don't retry. If the replacement "
        "is faulty too, escalate_ticket.",
    ),
    "order_not_cancellable": NextStep(
        "The order is {status}, and only an unshipped order can be cancelled: don't retry. "
        "For a delivered or lost order, check_refund_eligibility on its items gives the "
        "remedies.",
        "Only an unshipped order can be cancelled: don't retry. For a delivered or lost "
        "order, check_refund_eligibility on its items gives the remedies.",
    ),
    "invalid_ticket_state": NextStep(
        "The ticket is {status}, so it can't take that. Escalated and resolved are final: "
        "stop work on this ticket.",
        "The ticket's state doesn't allow that. Escalated and resolved are final: stop work "
        "on this ticket.",
    ),
    # Infrastructure
    "rate_limited": NextStep(
        "The store is busy: wait, then call once more. If it still refuses, escalate_ticket."
    ),
    "internal": NextStep(f"The store failed. {ESCALATE_IF_AGAIN}"),
    "unauthorized": NextStep(
        "The server's store key is wrong or missing: a setup problem you can't fix. Don't "
        f"retry; escalate_ticket. {STORE_DOWN}"
    ),
    TIMEOUT: NextStep(f"The store didn't answer in time. {ESCALATE_IF_AGAIN}"),
    UNREACHABLE: NextStep(
        f"Nothing reached the store. Try once more shortly; if it is still down, {STORE_DOWN}"
    ),
    BAD_RESPONSE: NextStep(f"The store's answer couldn't be read. {ESCALATE_IF_AGAIN}"),
}
"""The next step per error code: the store's `ErrorCode`s (checked against
`docs/openapi.json` by a test) and the client's own."""


def tool_message(error: StoreError, *, not_found: str | None = None) -> str:
    """The store's message and code, what the store's details add, and the next step.

    A 400's message is just "Invalid request.": which argument was wrong, and why, is in
    `details.errors`, so those go in too. Other details (numbers and names, like
    `max_refund_cents=3800`) follow as `name=value`: the store's message gives amounts in
    dollars, and the model works in cents. A 404's details only repeat the id its message
    names, so they are left out. A retry hint is added only when the store's own
    message doesn't already give it. The next step comes from `NEXT_STEPS`, except that
    `not_found` replaces it on a 404: only the calling tool knows which of its ids the store
    didn't know, and where the model gets a right one.
    """
    message = error.message
    problems = [
        f"{e['loc'][-1]}: {e['msg']}"
        for e in error.details.get("errors", [])
        if isinstance(e, dict) and e.get("loc") and e.get("msg")
    ]
    if problems:
        message += " " + "; ".join(problems) + "."
    facts = [
        f"{name}={value}"
        for name, value in error.details.items()
        if name not in HIDDEN_DETAILS and isinstance(value, str | int | float | bool | list)
    ]
    if error.code == NOT_FOUND:
        facts = []  # the message already names the unknown id
    if facts:
        message += " Details: " + ", ".join(facts) + "."
    message += f" (store error: {error.code})"
    if error.retry_after is not None and "retry after" not in error.message.lower():
        message += f" Retry after {error.retry_after} seconds."
    if not_found is not None and error.code == NOT_FOUND:
        message += f" Next: {not_found}"
    elif step := NEXT_STEPS.get(error.code):
        message += f" Next: {step.render(error.details)}"
    if error.maybe_applied:
        message += MAYBE_APPLIED
    return message


@contextmanager
def store_errors(*, not_found: str | None = None) -> Generator[None]:
    """Turn a `StoreError` into a `ToolError`; `not_found` is the hint for an unknown id."""
    try:
        yield
    except StoreError as e:
        raise ToolError(tool_message(e, not_found=not_found)) from e
