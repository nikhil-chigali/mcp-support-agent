"""What every write route shares: one transaction, an audit row, and idempotency.

A write route takes `IdempotentWrite` (POSTs that create something) or `Write`
(state changes such as resolve), and follows the same four steps:

    def create_refund(write: IdempotentWrite, body: RefundCreate) -> RefundOut:
        if replay := write.claim(body):          # 1. same key seen before: replay it
            return replay
        refund = ...                              # 2. the write itself
        write.audit("refund.create", refund, body)  # 3. one audit row, same transaction
        return write.finish(RefundOut(...))       # 4. store the response, commit

Everything happens in one transaction. If the route raises before `finish` (a
policy refusal, a bug), `get_session` rolls it all back: no rows, no audit, and
no claimed key, so a corrected retry with the same key runs normally.

Decisions: Store design tab, contract details "Idempotency and audit"; issue #11.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any

from fastapi import Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from store.api.deps import ApiKeyName, CaseId, DbSession, IdempotencyKey, Now
from store.api.errors import ApiError, ErrorCode
from store.models import AuditLog, IdempotencyRecord

REPLAY_HEADER = "Idempotent-Replayed"


def as_json(value: BaseModel | dict[str, Any] | None) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True)
    return value


def request_hash(method: str, path: str, body: BaseModel | dict[str, Any] | None) -> str:
    """SHA-256 of what makes two requests "the same": method, path, and the body.

    The body is canonical JSON (sorted keys, no spaces), so two bodies that mean the
    same thing hash the same whatever order their fields arrived in.
    """
    canonical = json.dumps(
        {"method": method, "path": path, "body": as_json(body)},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass
class Write:
    """One write request: who, for which case, when, and the transaction it runs in."""

    session: Session
    actor: str
    case_id: str
    now: datetime
    method: str
    path: str
    status_code: int  # the route's declared success status, e.g. 201

    def audit(self, action: str, entity: Any, payload: BaseModel | dict[str, Any] | None) -> None:
        """Record this change against the case. Same transaction, so it commits with it."""
        self.session.add(
            AuditLog(
                actor=self.actor,
                case_id=self.case_id,
                action=action,
                entity=entity.__tablename__,
                entity_id=entity.id,
                payload_json=as_json(payload) or {},
                created_at=self.now,
            )
        )

    def finish(self, response: BaseModel | dict[str, Any]) -> JSONResponse:
        """Commit the transaction and return the response with the route's status."""
        rendered = JSONResponse(status_code=self.status_code, content=as_json(response))
        self.session.commit()
        return rendered


@dataclass
class IdempotentWrite(Write):
    key: str
    _record: IdempotencyRecord | None = None

    def claim(self, body: BaseModel | dict[str, Any] | None) -> Response | None:
        """Claim the key for this request, or return the response to replay.

        INSERT ... ON CONFLICT DO NOTHING: if another request holding the same key
        hasn't committed yet, Postgres makes this insert wait for it. Then:
        - nothing was inserted, so the key is taken: replay it (same hash) or 409;
        - the other request rolled back, so the insert went through: carry on.
        """
        hashed = request_hash(self.method, self.path, body)
        claimed = self.session.execute(
            insert(IdempotencyRecord)
            .values(
                actor=self.actor,
                key=self.key,
                method=self.method,
                path=self.path,
                request_hash=hashed,
                created_at=self.now,
            )
            .on_conflict_do_nothing(index_elements=["actor", "key"])
            .returning(IdempotencyRecord.key)
        ).scalar_one_or_none()

        if claimed is not None:
            self._record = self.session.get(IdempotencyRecord, (self.actor, self.key))
            return None

        existing = self.session.scalars(
            select(IdempotencyRecord).where(
                IdempotencyRecord.actor == self.actor, IdempotencyRecord.key == self.key
            )
        ).one()
        if existing.request_hash != hashed:
            raise ApiError(
                ErrorCode.IDEMPOTENCY_CONFLICT,
                "This Idempotency-Key was already used with a different request.",
                idempotency_key=self.key,
                first_used_for=f"{existing.method} {existing.path}",
            )
        # Only complete records are ever committed, so these are always set here.
        assert existing.status_code is not None and existing.response_body is not None
        return Response(
            content=existing.response_body,
            status_code=existing.status_code,
            media_type="application/json",
            headers={REPLAY_HEADER: "true"},
        )

    def finish(self, response: BaseModel | dict[str, Any]) -> JSONResponse:
        """Store the exact response bytes on the claimed key, then commit."""
        assert self._record is not None, "call claim() before finish()"
        rendered = JSONResponse(status_code=self.status_code, content=as_json(response))
        self._record.status_code = rendered.status_code
        self._record.response_body = bytes(rendered.body).decode()
        self.session.commit()
        return rendered


def get_write(
    request: Request, session: DbSession, caller: ApiKeyName, case_id: CaseId, now: Now
) -> Write:
    return Write(
        session=session,
        actor=caller,
        case_id=case_id,
        now=now,
        method=request.method,
        path=request.url.path,
        status_code=request.scope["route"].status_code or 200,
    )


def get_idempotent_write(
    write: Annotated[Write, Depends(get_write)], key: IdempotencyKey
) -> IdempotentWrite:
    return IdempotentWrite(**vars(write), key=key)


WriteContext = Annotated[Write, Depends(get_write)]
IdempotentWriteContext = Annotated[IdempotentWrite, Depends(get_idempotent_write)]
