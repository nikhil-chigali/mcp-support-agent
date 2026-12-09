"""The ticket routes (#13): the queue, one ticket, and reply / escalate / resolve.

The seed holds no tickets (eval runs send theirs through reset), so each test inserts
the tickets it needs. The allowed transitions are the table in the Store design tab
(§1, Ticket lifecycle); test_every_cell_of_the_transition_table walks all of it.
"""

import threading
import time
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from store.models import (
    AuditLog,
    IdempotencyRecord,
    MessageAuthor,
    Ticket,
    TicketMessage,
    TicketStatus,
)
from store.seed import ANCHOR

from .conftest import AUTH, activity, waiting_on_locks

OPEN, WAITING = TicketStatus.OPEN, TicketStatus.WAITING
RESOLVED, ESCALATED = TicketStatus.RESOLVED, TicketStatus.ESCALATED
CASE = {**AUTH, "X-Case-Id": "case-13"}
HANDOFF = {"reason": "Refund over $200, manager declined", "summary": "Wants $280 for a mixer."}


def make_ticket(
    session: Session,
    status: TicketStatus = OPEN,
    *,
    filed: timedelta = timedelta(hours=1),
    email: str = "ines@example.com",
    **fields,
) -> int:
    """Insert a ticket filed `filed` before ANCHOR and commit it, as reset would.

    Committed, not just flushed: a refused request rolls its session back, and under
    the `db` fixture that would take an uncommitted ticket with it. (There, commit only
    releases a savepoint; the test's outer transaction still rolls everything back.)
    """
    ticket = Ticket(
        customer_email=email,
        subject="Grinder",
        body="It arrived broken.",
        status=status,
        created_at=ANCHOR - filed,
        **fields,
    )
    session.add(ticket)
    session.commit()
    return ticket.id


def message(client: TestClient, ticket_id: int, body: str = "Sorry! Refund on its way.", key="m1"):
    return client.post(
        f"/v1/tickets/{ticket_id}/messages",
        json={"body": body},
        headers={**CASE, "Idempotency-Key": key},
    )


def escalate(client: TestClient, ticket_id: int, body: dict | None = None):
    return client.post(f"/v1/tickets/{ticket_id}/escalate", json=body or HANDOFF, headers=CASE)


def resolve(client: TestClient, ticket_id: int):
    return client.post(f"/v1/tickets/{ticket_id}/resolve", headers=CASE)


def count(session: Session, model, *where) -> int:
    return session.scalar(select(func.count()).select_from(model).where(*where)) or 0


def error(response) -> dict:
    return response.json()["error"]


# --- Reads ----------------------------------------------------------------------


def test_the_queue_lists_open_tickets_oldest_first(client: TestClient, db):
    newer = make_ticket(db, filed=timedelta(hours=1))
    older = make_ticket(db, filed=timedelta(days=2))
    make_ticket(db, WAITING, filed=timedelta(days=5))
    response = client.get("/v1/tickets", headers=AUTH)
    assert response.status_code == 200
    assert [t["id"] for t in response.json()["tickets"]] == [older, newer]


def test_the_queue_can_list_another_status(client: TestClient, db):
    make_ticket(db)
    waiting = make_ticket(db, WAITING)
    response = client.get("/v1/tickets", params={"status": "waiting"}, headers=AUTH)
    assert [t["id"] for t in response.json()["tickets"]] == [waiting]


def test_one_ticket_comes_with_its_messages_oldest_first(client: TestClient, db):
    ticket_id = make_ticket(db)
    db.add_all(
        [
            TicketMessage(
                ticket_id=ticket_id, author=MessageAuthor.CUSTOMER, body="Hello?", created_at=ANCHOR
            ),
            TicketMessage(
                ticket_id=ticket_id,
                author=MessageAuthor.CUSTOMER,
                body="First",
                created_at=ANCHOR - timedelta(minutes=5),
            ),
        ]
    )
    db.commit()
    ticket = client.get(f"/v1/tickets/{ticket_id}", headers=AUTH).json()
    assert [m["body"] for m in ticket["messages"]] == ["First", "Hello?"]
    assert ticket["status"] == "open"
    assert ticket["escalation"] is None
    assert ticket["resolved_at"] is None


@pytest.mark.parametrize(
    "send",
    [
        lambda c: c.get("/v1/tickets/999999", headers=AUTH),
        lambda c: message(c, 999999),
        lambda c: escalate(c, 999999),
        lambda c: resolve(c, 999999),
    ],
    ids=["get", "message", "escalate", "resolve"],
)
def test_an_unknown_ticket_is_404(client: TestClient, db, send):
    response = send(client)
    assert response.status_code == 404
    assert error(response)["details"] == {"ticket_id": 999999}


# --- Messages -------------------------------------------------------------------


def test_a_reply_is_stored_as_the_agent_and_moves_the_ticket_to_waiting(client: TestClient, db):
    ticket_id = make_ticket(db)
    response = message(client, ticket_id)
    assert response.status_code == 201
    body = response.json()
    assert (body["author"], body["body"]) == ("agent", "Sorry! Refund on its way.")
    assert body["created_at"] == "2026-06-01T12:00:00Z"  # the store clock
    assert db.get(Ticket, ticket_id).status is WAITING
    row = db.scalars(select(AuditLog)).one()
    assert (row.case_id, row.action, row.entity) == ("case-13", "ticket.message", "ticket_messages")
    assert row.entity_id == body["id"]


def test_a_second_reply_keeps_the_ticket_waiting(client: TestClient, db):
    ticket_id = make_ticket(db)
    message(client, ticket_id, key="m1")
    assert message(client, ticket_id, "One more thing.", key="m2").status_code == 201
    assert db.get(Ticket, ticket_id).status is WAITING
    assert count(db, TicketMessage, TicketMessage.ticket_id == ticket_id) == 2


@pytest.mark.parametrize("blank", ["", "   ", "\n"])
def test_an_empty_message_is_400(client: TestClient, db, blank):
    response = message(client, make_ticket(db), blank)
    assert response.status_code == 400
    assert error(response)["details"]["errors"][0]["loc"] == ["body", "body"]


def test_a_retried_reply_replays_even_after_the_ticket_is_resolved(client: TestClient, db):
    """The key is checked before the status: a retry is the same request, not a new one."""
    ticket_id = make_ticket(db)
    first = message(client, ticket_id)
    resolve(client, ticket_id)
    again = message(client, ticket_id)
    assert again.status_code == 201
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.content == first.content
    assert count(db, TicketMessage) == 1


# --- Escalate -------------------------------------------------------------------


@pytest.mark.parametrize("status", [OPEN, WAITING])
def test_escalating_keeps_the_reason_and_summary_on_the_ticket(client: TestClient, db, status):
    ticket_id = make_ticket(db, status)
    response = escalate(client, ticket_id)
    assert response.status_code == 200
    ticket = response.json()
    assert ticket["status"] == "escalated"
    assert ticket["escalation"] == {**HANDOFF, "escalated_at": "2026-06-01T12:00:00Z"}
    assert ticket["messages"] == []  # not in the thread: that's the customer conversation
    row = db.scalars(select(AuditLog)).one()
    assert (row.action, row.entity, row.entity_id) == ("ticket.escalate", "tickets", ticket_id)
    assert row.payload_json == HANDOFF


def test_repeating_an_escalation_writes_nothing(client: TestClient, db):
    ticket_id = make_ticket(db)
    first = escalate(client, ticket_id)
    again = escalate(client, ticket_id)
    assert again.status_code == 200
    assert again.json() == first.json()
    assert count(db, AuditLog) == 1


def test_escalating_again_with_a_different_summary_is_409(client: TestClient, db):
    ticket_id = make_ticket(db)
    escalate(client, ticket_id)
    response = escalate(client, ticket_id, {**HANDOFF, "summary": "Something else."})
    assert response.status_code == 409
    assert error(response)["code"] == "invalid_ticket_state"
    assert db.get(Ticket, ticket_id).escalation_summary == HANDOFF["summary"]


def test_a_ticket_escalated_outside_the_api_has_no_body_to_match(client: TestClient, db):
    """Reset can insert an escalated ticket without a reason; escalating it again is a 409."""
    ticket_id = make_ticket(db, ESCALATED)
    assert escalate(client, ticket_id).status_code == 409
    assert client.get(f"/v1/tickets/{ticket_id}", headers=AUTH).json()["escalation"] is None


@pytest.mark.parametrize("field", ["reason", "summary"])
def test_an_escalation_needs_a_reason_and_a_summary(client: TestClient, db, field):
    response = escalate(client, make_ticket(db), {**HANDOFF, field: " "})
    assert response.status_code == 400
    assert error(response)["details"]["errors"][0]["loc"] == ["body", field]


def test_the_database_refuses_half_an_escalation(db):
    with pytest.raises(IntegrityError, match="ck_tickets_escalation_complete"):
        make_ticket(db, ESCALATED, escalation_reason="Why", escalated_at=ANCHOR)


# --- Resolve --------------------------------------------------------------------


def test_resolving_needs_a_reply_first(client: TestClient, db):
    ticket_id = make_ticket(db)
    response = resolve(client, ticket_id)
    assert response.status_code == 409
    assert error(response) == {
        "code": "invalid_ticket_state",
        "message": (
            "Reply to the customer before resolving: a ticket is resolved only from waiting."
        ),
        "details": {"ticket_id": ticket_id, "status": "open", "action": "resolve"},
    }
    assert db.get(Ticket, ticket_id).status is OPEN
    assert count(db, AuditLog) == 0


def test_reply_then_resolve(client: TestClient, db):
    ticket_id = make_ticket(db)
    message(client, ticket_id)
    response = resolve(client, ticket_id)
    assert response.status_code == 200
    ticket = response.json()
    assert (ticket["status"], ticket["resolved_at"]) == ("resolved", "2026-06-01T12:00:00Z")
    assert [m["author"] for m in ticket["messages"]] == ["agent"]
    actions = db.scalars(select(AuditLog.action).order_by(AuditLog.id)).all()
    assert actions == ["ticket.message", "ticket.resolve"]


def test_repeating_a_resolve_writes_nothing(client: TestClient, db):
    ticket_id = make_ticket(db, RESOLVED, resolved_at=ANCHOR - timedelta(days=1))
    response = resolve(client, ticket_id)
    assert response.status_code == 200
    assert response.json()["resolved_at"] == "2026-05-31T12:00:00Z"  # unchanged
    assert count(db, AuditLog) == 0


# --- The whole table ------------------------------------------------------------

# (status, action) -> the status code and the status after it, as in the Store design
# table. Repeats of an ending (200, no write) are covered by the tests above.
TABLE = {
    (OPEN, "message"): (201, WAITING),
    (OPEN, "escalate"): (200, ESCALATED),
    (OPEN, "resolve"): (409, OPEN),
    (WAITING, "message"): (201, WAITING),
    (WAITING, "escalate"): (200, ESCALATED),
    (WAITING, "resolve"): (200, RESOLVED),
    (RESOLVED, "message"): (409, RESOLVED),
    (RESOLVED, "escalate"): (409, RESOLVED),
    (RESOLVED, "resolve"): (200, RESOLVED),
    (ESCALATED, "message"): (409, ESCALATED),
    (ESCALATED, "escalate"): (409, ESCALATED),  # no stored body to match: see above
    (ESCALATED, "resolve"): (409, ESCALATED),
}
ACTIONS = {"message": message, "escalate": escalate, "resolve": resolve}


@pytest.mark.parametrize(("status", "action"), list(TABLE), ids=lambda v: str(v))
def test_every_cell_of_the_transition_table(client: TestClient, db, status, action):
    code, after = TABLE[(status, action)]
    resolved_at = ANCHOR if status is RESOLVED else None
    ticket_id = make_ticket(db, status, resolved_at=resolved_at)
    response = ACTIONS[action](client, ticket_id)
    assert response.status_code == code
    db.expire_all()
    assert db.get(Ticket, ticket_id).status is after
    if code == 409:
        assert error(response)["code"] == "invalid_ticket_state"
        assert count(db, AuditLog) == count(db, IdempotencyRecord) == 0
        assert count(db, TicketMessage) == 0


# --- Concurrency: the ticket row lock -------------------------------------------


def test_concurrent_endings_on_one_ticket_are_serialized(app: FastAPI, committing):
    """Resolve and escalate a waiting ticket at once: exactly one ending may win.

    The test holds the ticket's lock, waits until both requests are blocked on it,
    then lets go. Without the lock both would read `waiting` and both would pass.
    """
    with committing() as session:
        ticket_id = make_ticket(session, WAITING)
    results: dict[str, int] = {}

    def send(action: str):
        results[action] = ACTIONS[action](TestClient(app), ticket_id).status_code

    with committing() as holder, holder.begin():
        holder.execute(select(Ticket.id).where(Ticket.id == ticket_id).with_for_update())
        threads = [threading.Thread(target=send, args=(a,)) for a in ("resolve", "escalate")]
        for thread in threads:
            thread.start()
        with committing() as watcher:
            deadline = time.monotonic() + 5
            while waiting_on_locks(watcher) < 2:
                assert time.monotonic() < deadline, (
                    "the requests never waited for the ticket lock",
                    activity(watcher),
                    results,
                )
                time.sleep(0.05)
    for thread in threads:
        thread.join(timeout=10)

    assert sorted(results.values()) == [200, 409]
    with committing() as session:
        ticket = session.get(Ticket, ticket_id)
        assert ticket is not None
        winner = "resolve" if results["resolve"] == 200 else "escalate"
        assert ticket.status is (RESOLVED if winner == "resolve" else ESCALATED)
        assert (ticket.resolved_at is None) == (winner == "escalate")
        assert (ticket.escalated_at is None) == (winner == "resolve")
