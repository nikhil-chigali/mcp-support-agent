"""What every route shares: who is calling, for which case, the retry key, and a session.

Declared once here as ``Annotated`` aliases, so each route just lists what it needs
and the OpenAPI spec shows each header with the same name and description.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from hmac import compare_digest
from typing import Annotated

from fastapi import Depends, Header
from fastapi.security import APIKeyHeader
from pydantic import SecretStr
from sqlalchemy.orm import Session

from store.api.errors import ApiError, ErrorCode
from store.api.settings import ADMIN_NAME, ApiSettings, get_api_settings
from store.db import SessionLocal

# auto_error=False: a missing key reaches our dependency as None, so the 401 comes
# back in our error envelope instead of FastAPI's default {"detail": ...} body.
api_key_header = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
    description="Each key has a name, recorded as audit_log.actor.",
)

SentKey = Annotated[str | None, Depends(api_key_header)]
Settings = Annotated[ApiSettings, Depends(get_api_settings)]


def matches(sent: str, expected: SecretStr) -> bool:
    """Constant-time comparison: how long it takes doesn't leak how much of the key matched."""
    return compare_digest(sent.encode(), expected.get_secret_value().encode())


def require_api_key(key: SentKey, settings: Settings) -> str:
    """Return the caller's key name, or raise unauthorized.

    Every key is compared, even after a match, so the time taken doesn't reveal
    which entry in the list matched either.
    """
    if not key:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Missing X-API-Key header.")
    names = [name for name, expected in settings.api_keys.items() if matches(key, expected)]
    if not names:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Unknown API key.")
    return names[0]


def require_admin_key(key: SentKey, settings: Settings) -> str:
    """Only the admin key passes; a normal key is refused here, as on any unknown key."""
    if not key:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Missing X-API-Key header.")
    if settings.admin_api_key is None or not matches(key, settings.admin_api_key):
        raise ApiError(ErrorCode.UNAUTHORIZED, "This endpoint needs the admin key.")
    return ADMIN_NAME


ApiKeyName = Annotated[str, Depends(require_api_key)]
AdminKeyName = Annotated[str, Depends(require_admin_key)]


def get_now(settings: Settings) -> datetime:
    """The store's clock: FROZEN_NOW when set (eval runs), else the real time in UTC.

    Handlers never call datetime.now() themselves, so pinning the clock pins every
    answer that depends on the date.
    """
    return settings.frozen_now or datetime.now(UTC)


Now = Annotated[datetime, Depends(get_now)]


def get_session() -> Iterator[Session]:
    """One session per request. Writes commit through `store.api.writes`.

    If the handler raises (a refusal, a bug), everything it did is rolled back
    explicitly: a half-written refund, its audit row and its claimed
    idempotency key all disappear together.
    """
    with SessionLocal() as session:
        try:
            yield session
        except Exception:
            session.rollback()
            raise


DbSession = Annotated[Session, Depends(get_session)]

CaseId = Annotated[
    str,
    Header(
        alias="X-Case-Id",
        min_length=1,
        max_length=200,
        description="The MCP server's case_id; every write is logged against it.",
    ),
]

IdempotencyKey = Annotated[
    str,
    Header(
        alias="Idempotency-Key",
        min_length=1,
        max_length=200,
        description="Same key + same body replays the first response (same status and "
        "body, plus Idempotent-Replayed: true); same key + a different body is 409 "
        "idempotency_conflict. Only successful responses are stored, so a refused "
        "request can be retried, corrected, with the same key.",
    ),
]
