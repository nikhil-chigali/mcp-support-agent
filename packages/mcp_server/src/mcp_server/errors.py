"""Store failures as tool errors the model can read.

The SDK puts a `ToolError`'s message in the result (`isError: true`) for the model to read.
Any other exception reaches the model as just "Error executing tool <name>", so every tool
wraps its store calls in `store_errors()`.

For now the message is the store's own, plus the store's details (the numbers behind a
refusal, e.g. `max_refund_cents`), plus a retry hint when the store gave one, plus the calling
tool's hint for an unknown id (which id to check, and which tool finds it). A write that may
have happened anyway says so, and that repeating it is safe. Messages written per error code,
saying what to try next, come later in Phase 3 (#42).
"""

from collections.abc import Generator
from contextlib import contextmanager

from mcp.server.mcpserver.exceptions import ToolError

from mcp_server.store_client import StoreError

NOT_FOUND = "not_found"

HIDDEN_DETAILS = frozenset({"errors", "idempotency_key"})
"""Details not listed as `name=value`: `errors` is rendered on its own, and the key is the
server's business (the model can't set it, so showing it would only invite it to try)."""

MAYBE_APPLIED = (
    " The store may have done this anyway. Calling this tool again with exactly the same "
    "arguments is safe: a repeat is recognised and done only once, and the result says "
    "whether it had already happened."
)


def tool_message(error: StoreError, *, not_found: str | None = None) -> str:
    """The store's message and code, plus what the store's details add.

    A 400's message is just "Invalid request.": which argument was wrong, and why, is in
    `details.errors`, so those go in too. Other details (numbers and names, like
    `max_refund_cents=3800`) follow as `name=value`: the store's message gives amounts in
    dollars, and the model works in cents. A 404's details only repeat the id its message
    names, so they are left out. A retry hint is added only when the store's own
    message doesn't already give it. `not_found` is added to a 404: only the calling tool
    knows which of its ids the store didn't know, and where the model gets a right one.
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
        message += f" {not_found}"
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
