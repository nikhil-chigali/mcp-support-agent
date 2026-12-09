"""The ops routes (#14): /health, and the reset the eval harness calls before each run."""

from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from store.api.errors import ApiError, ErrorCode
from store.api.routes import admin
from store.models import AuditLog, Customer, Order, Refund, Ticket, TicketMessage
from store.seed import ANCHOR, TOTAL_CUSTOMERS, TOTAL_ORDERS

from .conftest import ADMIN_AUTH, AUTH

FILED = ANCHOR - timedelta(hours=2)


def ticket(**fields) -> dict:
    return {
        "customer_email": "ines@example.com",
        "subject": "Grinder",
        "body": "It arrived broken.",
        "created_at": FILED.isoformat(),
        **fields,
    }


def reset(client: TestClient, tickets: list[dict] | None = None, headers=ADMIN_AUTH):
    return client.post("/v1/admin/reset", json={"tickets": tickets or []}, headers=headers)


def count(session: Session, model, *where) -> int:
    return session.scalar(select(func.count()).select_from(model).where(*where)) or 0


def orders_by_id(session: Session) -> dict[int, str]:
    rows = session.execute(
        select(Order.id, Customer.email).join(Customer, Customer.id == Order.customer_id)
    )
    return {order_id: email for order_id, email in rows}


# --- Health ---------------------------------------------------------------------


def test_health_answers_without_a_key_or_a_database(client: TestClient):
    """No `db` fixture: this app refuses every database access, so a 200 proves the
    route never touches Postgres and would answer with it down."""
    response = client.get("/health")
    assert (response.status_code, response.json()) == (200, {"status": "ok"})


# --- Reset: who may call it -----------------------------------------------------


@pytest.mark.parametrize("headers", [AUTH, {}], ids=["normal-key", "no-key"])
def test_reset_needs_the_admin_key(client: TestClient, db, headers):
    response = reset(client, headers=headers)
    assert response.status_code == 401
    assert count(db, Order) == TOTAL_ORDERS  # nothing was wiped


# --- Reset: what it does --------------------------------------------------------


def test_reset_reloads_the_world_and_inserts_the_tickets(client: TestClient, db):
    messages = [
        {"author": "customer", "body": "Any news?", "created_at": ANCHOR.isoformat()},
    ]
    response = reset(client, [ticket(), ticket(subject="Kettle", messages=messages)])
    assert response.status_code == 200
    assert response.json() == {
        "customers": TOTAL_CUSTOMERS,
        "orders": TOTAL_ORDERS,
        "tickets": 2,
        "now": "2026-06-01T12:00:00Z",
        "faults": None,
    }
    queue = client.get("/v1/tickets", headers=AUTH).json()["tickets"]
    assert [t["subject"] for t in queue] == ["Grinder", "Kettle"]
    kettle = client.get(f"/v1/tickets/{queue[1]['id']}", headers=AUTH).json()
    assert [(m["author"], m["body"]) for m in kettle["messages"]] == [("customer", "Any news?")]


def test_reset_can_insert_a_ticket_in_any_status(client: TestClient, db):
    reset(client, [ticket(status="waiting")])
    assert db.scalars(select(Ticket.status)).one() == "waiting"


def test_reset_wipes_what_the_last_run_wrote(client: TestClient, db):
    reset(client, [ticket()])
    ticket_id = client.get("/v1/tickets", headers=AUTH).json()["tickets"][0]["id"]
    headers = {**AUTH, "X-Case-Id": "case-1", "Idempotency-Key": "k1"}
    client.post(f"/v1/tickets/{ticket_id}/messages", json={"body": "On it."}, headers=headers)
    assert count(db, AuditLog) == 1

    reset(client)
    assert count(db, Ticket) == count(db, TicketMessage) == count(db, AuditLog) == 0
    refunds_in_seed = count(db, Refund)
    reset(client)
    assert count(db, Refund) == refunds_in_seed  # the seed's prior refunds, no more


def test_scenario_order_ids_are_the_same_after_every_reset(client: TestClient, db, scenarios):
    before = orders_by_id(db)
    reset(client, [ticket()])
    reset(client)
    assert orders_by_id(db) == before
    for seeded in scenarios.values():
        assert before[seeded.order_id] == seeded.email


def test_reset_never_touches_the_schema(client: TestClient, db):
    version = db.scalar(text("SELECT version_num FROM alembic_version"))
    reset(client)
    assert db.scalar(text("SELECT version_num FROM alembic_version")) == version


# --- Reset: bad tickets are refused before anything is wiped ---------------------


@pytest.mark.parametrize(
    ("bad", "loc"),
    [
        (ticket(created_at="2026-06-01T10:00:00"), ["body", "tickets", 0, "created_at"]),
        (ticket(body=" "), ["body", "tickets", 0, "body"]),
        (ticket(status="lost"), ["body", "tickets", 0, "status"]),
        (
            ticket(
                messages=[
                    {
                        "author": "customer",
                        "body": "Before the ticket?",
                        "created_at": (FILED - timedelta(minutes=1)).isoformat(),
                    }
                ]
            ),
            ["body", "tickets", 0],
        ),
    ],
    ids=["naive-datetime", "blank-body", "unknown-status", "message-before-ticket"],
)
def test_a_malformed_ticket_is_400(client: TestClient, db, bad, loc):
    response = reset(client, [bad])
    assert response.status_code == 400
    assert response.json()["error"]["details"]["errors"][0]["loc"] == loc


def test_a_ticket_filed_after_the_store_clock_is_400_and_wipes_nothing(client: TestClient, db):
    reset(client, [ticket(subject="Kept")])
    later = (ANCHOR + timedelta(minutes=1)).isoformat()
    response = reset(client, [ticket(), ticket(created_at=later)])
    assert response.status_code == 400
    assert response.json()["error"]["details"] == {
        "ticket": 1,
        "created_at": "2026-06-01T12:01:00+00:00",
        "now": "2026-06-01T12:00:00+00:00",
    }
    assert db.scalars(select(Ticket.subject)).all() == ["Kept"]


# --- Reset: one transaction (real commits) --------------------------------------


def test_a_reset_that_fails_half_way_leaves_the_previous_data(
    app: FastAPI, committing, monkeypatch
):
    """The failure comes after TRUNCATE and the reseed. Postgres rolls TRUNCATE back
    with the rest, so the last run's tickets and writes are all still there."""
    client = TestClient(app)
    assert reset(client, [ticket(subject="Before")]).status_code == 200

    def broken_insert(session, spec):
        raise ApiError(ErrorCode.INTERNAL, "Failed after the wipe.")

    monkeypatch.setattr(admin, "insert_ticket", broken_insert)
    assert reset(client, [ticket(subject="After")]).status_code == 500

    with committing() as session:
        assert session.scalars(select(Ticket.subject)).all() == ["Before"]
        assert count(session, Order) == TOTAL_ORDERS
