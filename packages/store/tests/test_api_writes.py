"""The write layer (#11): idempotency keys, replays, rollback on refusal, the audit log.

The real write routes are still stubs, so a probe route that creates a customer
goes through the same four steps they will: claim, write, audit, finish.
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from store.api.deps import get_session
from store.api.errors import ApiError, ErrorCode
from store.api.schemas import Request
from store.api.settings import ApiSettings, get_api_settings
from store.api.writes import REPLAY_HEADER, IdempotentWriteContext, request_hash
from store.models import AuditLog, Customer, IdempotencyRecord
from store.seed import ANCHOR, build_world, reset

from .conftest import ADMIN_KEY, MCP_KEY

PROBE = "/v1/_probe/customers"
OTHER_KEY = "test-other-caller-key"


class ProbeBody(Request):
    email: str
    fail: bool = False  # refuse after writing, like a policy refusal would
    sleep: float = 0  # hold the transaction open, for the concurrency tests


@pytest.fixture
def app(app: FastAPI) -> FastAPI:
    settings = ApiSettings(
        api_keys={"mcp-server": SecretStr(MCP_KEY), "other-caller": SecretStr(OTHER_KEY)},
        admin_api_key=SecretStr(ADMIN_KEY),
        frozen_now=ANCHOR,
    )
    app.dependency_overrides[get_api_settings] = lambda: settings

    @app.post(PROBE, status_code=201)
    def create_customer(write: IdempotentWriteContext, body: ProbeBody):
        if replay := write.claim(body):
            return replay
        time.sleep(body.sleep)
        customer = Customer(name="Probe Customer", email=body.email, created_at=write.now)
        write.session.add(customer)
        write.session.flush()
        if body.fail:
            raise ApiError(ErrorCode.NOT_ELIGIBLE, "Refused after writing.")
        write.audit("customer.create", customer, body)
        return write.finish({"id": customer.id, "email": customer.email})

    return app


def post(client: TestClient, body: dict, key: str = "key-1", api_key: str = MCP_KEY, **headers):
    return client.post(
        PROBE,
        json=body,
        headers={"X-API-Key": api_key, "X-Case-Id": "case-42", "Idempotency-Key": key, **headers},
    )


def count(session: Session, model, *where) -> int:
    return session.scalar(select(func.count()).select_from(model).where(*where)) or 0


# --- Replays --------------------------------------------------------------------


def test_the_first_call_writes_and_returns_the_route_status(client: TestClient, db):
    response = post(client, {"email": "first@example.com"})
    assert response.status_code == 201
    assert REPLAY_HEADER not in response.headers
    assert response.json()["email"] == "first@example.com"
    assert count(db, IdempotencyRecord) == 1


def test_a_retry_replays_the_exact_response_and_writes_nothing(client: TestClient, db):
    first = post(client, {"email": "retry@example.com"})
    again = post(client, {"email": "retry@example.com"})
    assert again.status_code == 201  # the original status, not 200
    assert again.content == first.content
    assert again.headers[REPLAY_HEADER] == "true"
    assert count(db, Customer, Customer.email == "retry@example.com") == 1
    assert count(db, AuditLog) == 1


def test_field_order_and_defaults_dont_change_the_request(client: TestClient, db):
    post(client, {"email": "order@example.com", "fail": False})
    again = post(client, {"sleep": 0, "email": "order@example.com"})
    assert again.headers[REPLAY_HEADER] == "true"


def test_the_same_key_with_a_different_body_is_409(client: TestClient, db):
    post(client, {"email": "one@example.com"})
    response = post(client, {"email": "two@example.com"})
    assert response.status_code == 409
    assert response.json()["error"] == {
        "code": "idempotency_conflict",
        "message": "This Idempotency-Key was already used with a different request.",
        "details": {"idempotency_key": "key-1", "first_used_for": f"POST {PROBE}"},
    }


def test_keys_are_scoped_per_caller(client: TestClient, db):
    post(client, {"email": "mine@example.com"})
    theirs = post(client, {"email": "theirs@example.com"}, api_key=OTHER_KEY)
    assert theirs.status_code == 201  # same key string, different caller: no conflict
    assert REPLAY_HEADER not in theirs.headers
    assert count(db, IdempotencyRecord) == 2


# --- Refusals -------------------------------------------------------------------


def test_a_refusal_leaves_nothing_behind(client: TestClient, db):
    response = post(client, {"email": "refused@example.com", "fail": True})
    assert response.status_code == 422
    assert count(db, Customer, Customer.email == "refused@example.com") == 0
    assert count(db, IdempotencyRecord) == 0
    assert count(db, AuditLog) == 0


def test_a_refused_request_can_be_retried_corrected_with_the_same_key(client: TestClient, db):
    """The R7 flow: approval_required, the manager approves, the same key comes back."""
    assert post(client, {"email": "r7@example.com", "fail": True}).status_code == 422
    retried = post(client, {"email": "r7@example.com"})  # a different body, same key
    assert retried.status_code == 201
    assert REPLAY_HEADER not in retried.headers


# --- Audit ----------------------------------------------------------------------


def test_each_write_leaves_one_audit_row(client: TestClient, db):
    customer_id = post(client, {"email": "audited@example.com"}).json()["id"]
    row = db.scalars(select(AuditLog)).one()
    assert (row.actor, row.case_id, row.action) == ("mcp-server", "case-42", "customer.create")
    assert (row.entity, row.entity_id) == ("customers", customer_id)
    assert row.payload_json == {"email": "audited@example.com", "fail": False, "sleep": 0}
    assert row.created_at == ANCHOR  # the store clock, not the database's now()


# --- Headers --------------------------------------------------------------------


@pytest.mark.parametrize("missing", ["Idempotency-Key", "X-Case-Id"])
def test_writes_need_both_headers(client: TestClient, db, missing):
    headers = {"X-API-Key": MCP_KEY, "X-Case-Id": "case-42", "Idempotency-Key": "key-1"}
    del headers[missing]
    response = client.post(PROBE, json={"email": "x@example.com"}, headers=headers)
    assert response.status_code == 400
    assert response.json()["error"]["details"]["errors"][0]["loc"] == ["header", missing]


# --- The hash -------------------------------------------------------------------


def test_the_hash_ignores_field_order_but_not_method_path_or_body():
    base = request_hash("POST", "/v1/refunds", {"a": 1, "b": 2})
    assert request_hash("POST", "/v1/refunds", {"b": 2, "a": 1}) == base
    assert request_hash("POST", "/v1/replacements", {"a": 1, "b": 2}) != base
    assert request_hash("PUT", "/v1/refunds", {"a": 1, "b": 2}) != base
    assert request_hash("POST", "/v1/refunds", {"a": 1, "b": 3}) != base


# --- Concurrency (real commits, separate connections) ---------------------------


@pytest.fixture
def committing(app: FastAPI, seeded_engine):
    """Each request gets its own session and really commits, like production.

    Two requests at once need two connections, which the rollback-only `db`
    fixture can't give. The seed is reloaded afterwards for the next tests.
    """
    make_session = sessionmaker(seeded_engine)

    def request_session():
        with make_session() as session:
            try:
                yield session
            except Exception:
                session.rollback()
                raise

    app.dependency_overrides[get_session] = request_session
    yield make_session
    with make_session() as session, session.begin():
        reset(session, build_world())


def race(app: FastAPI, first: dict, second: dict):
    """Send `first`, then `second` while `first` still holds its transaction open."""
    started = threading.Event()

    def send(body, wait_for=None):
        if wait_for:
            wait_for.wait()
            time.sleep(0.1)  # let the first request claim the key and start sleeping
        else:
            started.set()
        return post(TestClient(app), body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(send, first)
        b = pool.submit(send, second, started)
        return a.result(), b.result()


def test_a_concurrent_duplicate_waits_then_replays(app: FastAPI, committing):
    body = {"email": "race@example.com", "sleep": 0.5}
    a, b = race(app, body, body)
    assert (a.status_code, b.status_code) == (201, 201)
    assert REPLAY_HEADER not in a.headers
    assert b.headers[REPLAY_HEADER] == "true"
    assert b.content == a.content
    with committing() as session:
        assert count(session, Customer, Customer.email == "race@example.com") == 1


def test_a_concurrent_retry_proceeds_when_the_first_is_refused(app: FastAPI, committing):
    a, b = race(
        app,
        {"email": "race2@example.com", "sleep": 0.5, "fail": True},
        {"email": "race2@example.com"},
    )
    assert a.status_code == 422
    assert b.status_code == 201  # the first rolled back, so its key was never taken
    assert REPLAY_HEADER not in b.headers
