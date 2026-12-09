"""Fault injection (#15): 429s, 500s, lost responses, latency and renamed keys.

Most tests set the faults straight on the app (`switch_on`) and call the policy text
route, which needs no database. The reset tests check that the reset body is the
only switch; the write tests use the seed's r2-day-30 knife ($50.00, damaged on
day 30: a full refund is allowed).
"""

import time
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from store.api.schemas import FaultSettings
from store.models import OrderItem, Refund
from store.seed import ANCHOR

from .conftest import ADMIN_AUTH, AUTH

POLICY = "/v1/policy/refunds"


def switch_on(app: FastAPI, **settings) -> None:
    app.state.faults.configure(FaultSettings(**settings))


def statuses(client: TestClient, n: int = 40) -> list[int]:
    return [client.get(POLICY, headers=AUTH).status_code for _ in range(n)]


def knife(db: Session, scenarios) -> OrderItem:
    order_id = scenarios["r2-day-30"].order_id
    return db.scalars(select(OrderItem).where(OrderItem.order_id == order_id)).one()


def refund(client: TestClient, item: OrderItem, amount: int = 5000, key: str = "k1"):
    body = {"order_item_id": item.id, "amount_cents": amount, "reason": "damaged"}
    headers = {**AUTH, "X-Case-Id": "case-15", "Idempotency-Key": key}
    return client.post("/v1/refunds", json=body, headers=headers)


def refunds_of(db: Session, item: OrderItem) -> int:
    query = select(func.count()).select_from(Refund).where(Refund.order_item_id == item.id)
    return db.scalar(query) or 0


# --- Off by default, switched by reset ------------------------------------------


def test_faults_are_off_until_a_reset_turns_them_on(app: FastAPI, client: TestClient):
    assert app.state.faults.settings is None
    assert set(statuses(client, 5)) == {200}


def test_reset_turns_faults_on_and_a_reset_without_them_turns_them_off(client: TestClient, db):
    on = client.post("/v1/admin/reset", json={"faults": {"rate_limited": 1}}, headers=ADMIN_AUTH)
    assert on.json()["faults"]["rate_limited"] == 1
    assert client.get(POLICY, headers=AUTH).status_code == 429

    # The reset itself is never faulted, so a fault run can always be ended.
    off = client.post("/v1/admin/reset", json={}, headers=ADMIN_AUTH)
    assert (off.status_code, off.json()["faults"]) == (200, None)
    assert client.get(POLICY, headers=AUTH).status_code == 200


def test_a_refused_reset_keeps_the_faults_it_found(app: FastAPI, client: TestClient, db):
    """The handler runs and refuses (a ticket filed after the clock), so nothing
    commits: the previous run's faults stay, like its data."""
    switch_on(app, rate_limited=1)
    future = {
        "customer_email": "ines@example.com",
        "subject": "Grinder",
        "body": "It arrived broken.",
        "created_at": (ANCHOR + timedelta(days=1)).isoformat(),
    }
    bad = {"tickets": [future], "faults": None}
    assert client.post("/v1/admin/reset", json=bad, headers=ADMIN_AUTH).status_code == 400
    assert client.get(POLICY, headers=AUTH).status_code == 429


@pytest.mark.parametrize(
    "faults",
    [
        {"rate_limited": 0.6, "internal_error": 0.5},
        {"rate_limited": 1.5},
        {"latency_ms": -1},
        {"rename": {"delivered_at": " "}},
        {"surprise": 1},
    ],
    ids=["shares-over-one", "share-over-one", "negative-latency", "blank-rename", "unknown"],
)
def test_bad_fault_settings_are_400(client: TestClient, db, faults):
    response = client.post("/v1/admin/reset", json={"faults": faults}, headers=ADMIN_AUTH)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_error"


def test_health_and_admin_routes_are_never_faulted(app: FastAPI, client: TestClient):
    switch_on(app, rate_limited=1, latency_ms=0)
    assert client.get("/health").status_code == 200
    # Reaches the route (401 for a normal key) instead of being rate limited.
    assert client.post("/v1/admin/reset", json={}, headers=AUTH).status_code == 401


# --- Each fault -----------------------------------------------------------------


def test_rate_limited_is_429_with_retry_after_in_the_envelope(app: FastAPI, client: TestClient):
    switch_on(app, rate_limited=1, retry_after_seconds=7)
    response = client.get(POLICY, headers=AUTH)
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "7"
    error = response.json()["error"]
    assert (error["code"], error["details"]) == ("rate_limited", {"retry_after_seconds": 7})


def test_rate_limited_comes_before_auth(app: FastAPI, client: TestClient):
    """Like a real rate limiter in front of the API: the key is never checked."""
    switch_on(app, rate_limited=1)
    assert client.get(POLICY).status_code == 429


def test_an_internal_error_comes_before_the_handler_so_nothing_is_written(
    app: FastAPI, client: TestClient, db, scenarios
):
    item = knife(db, scenarios)
    switch_on(app, internal_error=1)
    response = refund(client, item)
    assert response.status_code == 500
    assert response.json()["error"] == {
        "code": "internal",
        "message": "Internal error.",
        "details": {},
    }
    assert refunds_of(db, item) == 0

    # The key was never claimed: the retry is a first attempt, not a replay.
    app.state.faults.configure(None)
    retry = refund(client, item)
    assert retry.status_code == 201
    assert "Idempotent-Replayed" not in retry.headers


def test_a_lost_response_commits_the_write_and_the_retry_replays_it(
    app: FastAPI, client: TestClient, db, scenarios
):
    """The case idempotency keys exist for: the refund happened, the caller saw a 500."""
    item = knife(db, scenarios)
    switch_on(app, lost_response=1)
    lost = refund(client, item)
    assert lost.status_code == 500
    assert lost.json()["error"]["code"] == "internal"
    assert refunds_of(db, item) == 1

    app.state.faults.configure(None)
    retry = refund(client, item)
    assert retry.status_code == 201
    assert retry.headers["Idempotent-Replayed"] == "true"
    assert refunds_of(db, item) == 1


def test_a_lost_response_passes_refusals_and_reads_through(
    app: FastAPI, client: TestClient, db, scenarios
):
    """Nothing was written, so there's nothing to lose; and GETs never lose anything."""
    item = knife(db, scenarios)
    switch_on(app, lost_response=1)
    too_much = refund(client, item, amount=5001)
    assert too_much.status_code == 422
    assert too_much.json()["error"]["code"] == "amount_exceeds_max"
    assert client.get(POLICY, headers=AUTH).status_code == 200


def test_latency_delays_every_response(app: FastAPI, client: TestClient):
    switch_on(app, latency_ms=60)
    started = time.perf_counter()
    response = client.get(POLICY, headers=AUTH)
    assert response.status_code == 200
    assert time.perf_counter() - started >= 0.06


def test_rename_changes_keys_wherever_they_appear(app: FastAPI, client: TestClient, db, scenarios):
    order_id = scenarios["r2-day-30"].order_id
    plain = client.get(f"/v1/orders/{order_id}", headers=AUTH).json()

    switch_on(app, rename={"delivered_at": "delivery_date", "unit_price_cents": "unit_price"})
    response = client.get(f"/v1/orders/{order_id}", headers=AUTH)
    renamed = response.json()

    assert "delivered_at" not in renamed
    assert renamed["delivery_date"] == plain["delivered_at"]
    assert [i["unit_price"] for i in renamed["items"]] == [
        i["unit_price_cents"] for i in plain["items"]
    ]
    assert int(response.headers["content-length"]) == len(response.content)


def test_rename_reaches_injected_errors_too(app: FastAPI, client: TestClient):
    """A renamed key is a change to the whole API, error bodies included."""
    switch_on(app, rate_limited=1, rename={"details": "info"})
    assert set(client.get(POLICY, headers=AUTH).json()["error"]) == {"code", "message", "info"}


# --- Reproducible ---------------------------------------------------------------


def test_the_same_seed_gives_the_same_faults_on_the_same_requests(app: FastAPI, client: TestClient):
    switch_on(app, rate_limited=0.3, internal_error=0.2, seed=7)
    first = statuses(client)
    switch_on(app, rate_limited=0.3, internal_error=0.2, seed=7)
    again = statuses(client)
    switch_on(app, rate_limited=0.3, internal_error=0.2, seed=8)
    other = statuses(client)

    assert first == again
    assert first != other
    assert {200, 429, 500} <= set(first)


def test_a_retry_is_a_new_draw(app: FastAPI, client: TestClient):
    """At a 50% rate, a caller that retries gets through: no request is stuck faulting."""
    switch_on(app, rate_limited=0.5, seed=1)
    tries = statuses(client, 20)
    assert 429 in tries
    assert 200 in tries
