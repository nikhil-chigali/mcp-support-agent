"""Fault injection: make the store misbehave on purpose, so the MCP server's error
handling is tested against real failures (Store design §4, "Faults").

Faults are switched on only by the reset body (``POST /v1/admin/reset`` with
``faults``); a reset without it turns them off. The settings live in this process's
memory, so a restart turns them off too. Off, the middleware passes every request
straight through.

One draw per request, from a generator seeded at reset, in arrival order: the same
request sequence meets the same faults, and a retry is a new draw.

- ``rate_limited``: 429, with ``Retry-After``, before the handler.
- ``internal_error``: 500 before the handler, so nothing is written.
- ``lost_response``: POSTs only. The handler runs and commits, then a success is
  swapped for a 500, so the caller can't tell whether the write happened. A retry
  with the same ``Idempotency-Key`` replays the stored response.
- ``latency_ms``: a delay on every response.
- ``rename``: response keys renamed wherever they appear, on every response, like an
  unannounced API change.
"""

import asyncio
import json
import random
from enum import StrEnum, auto
from typing import Any

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from store.api.errors import ErrorCode, envelope
from store.api.schemas import FaultSettings


class Fault(StrEnum):
    NONE = auto()
    RATE_LIMITED = auto()
    INTERNAL_ERROR = auto()
    LOST_RESPONSE = auto()


class FaultInjector:
    """The current settings and their generator; one per app, replaced by each reset."""

    def __init__(self) -> None:
        self.configure(None)

    def configure(self, settings: FaultSettings | None) -> None:
        self.settings = settings
        self.random = random.Random(settings.seed if settings else 0)

    def draw(self, settings: FaultSettings, method: str) -> Fault:
        """One draw per request, whatever its method, so the sequence stays aligned:
        request n meets the same fault in every run with the same seed."""
        point = self.random.random()
        for fault, share in (
            (Fault.RATE_LIMITED, settings.rate_limited),
            (Fault.INTERNAL_ERROR, settings.internal_error),
            (Fault.LOST_RESPONSE, settings.lost_response if method == "POST" else 0),
        ):
            if point < share:
                return fault
            point -= share
        return Fault.NONE


def affected(path: str) -> bool:
    """Every /v1 route except the admin ones, so a reset can always turn faults off."""
    return path.startswith("/v1/") and not path.startswith("/v1/admin/")


class FaultMiddleware:
    def __init__(self, app: ASGIApp, injector: FaultInjector) -> None:
        self.app = app
        self.injector = injector

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Read once: a reset during this request changes the next request, not this one.
        settings = self.injector.settings
        if scope["type"] != "http" or settings is None or not affected(scope["path"]):
            await self.app(scope, receive, send)
            return

        fault = self.injector.draw(settings, scope["method"])
        if settings.latency_ms:
            await asyncio.sleep(settings.latency_ms / 1000)
        if settings.rename:
            send = renaming(send, settings.rename)

        if fault is Fault.RATE_LIMITED:
            wait = settings.retry_after_seconds
            response = envelope(
                ErrorCode.RATE_LIMITED,
                f"Too many requests; retry after {wait} seconds.",
                {"retry_after_seconds": wait},
            )
            response.headers["Retry-After"] = str(wait)
        elif fault is Fault.INTERNAL_ERROR:
            # Worded like a real 500: the caller can't tell this one was injected.
            response = envelope(ErrorCode.INTERNAL, "Internal error.")
        elif fault is Fault.LOST_RESPONSE:
            await lose_success(self.app, scope, receive, send)
            return
        else:
            await self.app(scope, receive, send)
            return
        await response(scope, receive, send)


async def lose_success(app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
    """Run the handler (it commits), then swap a success for a 500.

    A refusal is passed on as it is: nothing was written, so there's nothing to lose.
    """
    messages: list[Message] = []

    async def keep(message: Message) -> None:
        messages.append(message)

    await app(scope, receive, keep)
    status = next(m["status"] for m in messages if m["type"] == "http.response.start")
    if 200 <= status < 300:
        await envelope(ErrorCode.INTERNAL, "Internal error.")(scope, receive, send)
        return
    for message in messages:
        await send(message)


def renaming(send: Send, rename: dict[str, str]) -> Send:
    """A `send` that renames keys in a JSON response body before it goes out.

    The body is collected first (it may come in several messages), and
    Content-Length is set again to match the new body.
    """
    start: Message | None = None
    chunks: list[bytes] = []

    async def send_renamed(message: Message) -> None:
        nonlocal start
        if message["type"] == "http.response.start":
            start = message
            return
        if message["type"] != "http.response.body" or start is None:
            await send(message)
            return
        chunks.append(message.get("body", b""))
        if message.get("more_body", False):
            return
        body = b"".join(chunks)
        headers = MutableHeaders(scope=start)
        if body and headers.get("content-type", "").startswith("application/json"):
            body = dump(rename_keys(json.loads(body), rename))
            headers["content-length"] = str(len(body))
        await send(start)
        await send({"type": "http.response.body", "body": body})

    return send_renamed


def rename_keys(value: Any, rename: dict[str, str]) -> Any:
    if isinstance(value, dict):
        return {rename.get(k, k): rename_keys(v, rename) for k, v in value.items()}
    if isinstance(value, list):
        return [rename_keys(v, rename) for v in value]
    return value


def dump(value: Any) -> bytes:
    """JSON the way Starlette's JSONResponse writes it, so only the keys differ."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
