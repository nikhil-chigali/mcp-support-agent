"""Headers every route shares: who is calling, for which case, and the retry key.

Declared once here as ``Annotated`` aliases, so each route just lists what it needs
and the OpenAPI spec shows each header with the same name and description.
"""

from typing import Annotated

from fastapi import Depends, Header
from fastapi.security import APIKeyHeader

# auto_error=False: a missing key reaches our dependency as None, so the 401 comes
# back in our error envelope instead of FastAPI's default {"detail": ...} body.
api_key_header = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
    description="Each key has a name, recorded as audit_log.actor.",
)


def require_api_key(key: Annotated[str | None, Depends(api_key_header)]) -> str:
    """Return the caller's key name, or raise unauthorized. (Step 4: real key lookup.)"""
    raise NotImplementedError


def require_admin_key(key: Annotated[str | None, Depends(api_key_header)]) -> str:
    """Like require_api_key, but only the admin key passes. Used by /v1/admin/*."""
    raise NotImplementedError


ApiKeyName = Annotated[str, Depends(require_api_key)]
AdminKeyName = Annotated[str, Depends(require_admin_key)]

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
        description="Same key + same body returns the first response; same key + a "
        "different body is 409 idempotency_conflict.",
    ),
]
