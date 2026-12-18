"""The money writes (#12): refunds, cancel, replacements, against the seed scenarios.

The policy's own tests cover every rule; these check that each write re-runs it,
writes the right rows, and refuses without writing anything. The clock is at ANCHOR.
"""

import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from store.models import (
    AuditLog,
    IdempotencyRecord,
    Order,
    OrderItem,
    Product,
    Refund,
    Replacement,
    Return,
)
from store.seed import ANCHOR

from .conftest import AUTH, activity, waiting_on_locks


def headers(key: str) -> dict[str, str]:
    return {**AUTH, "X-Case-Id": "case-7", "Idempotency-Key": key}


def item_of(db: Session, scenarios, key: str, sku: str | None = None) -> OrderItem:
    query = (
        select(OrderItem)
        .join(Product, Product.id == OrderItem.product_id)
        .where(OrderItem.order_id == scenarios[key].order_id)
    )
    if sku:
        query = query.where(Product.sku == sku)
    return db.scalars(query).one()


def refund(client: TestClient, order_item_id: int, amount: int, reason: str, key="r1", **extra):
    body = {"order_item_id": order_item_id, "amount_cents": amount, "reason": reason, **extra}
    return client.post("/v1/refunds", json=body, headers=headers(key))


def count(db: Session, model, *where) -> int:
    return db.scalar(select(func.count()).select_from(model).where(*where)) or 0


def error(response) -> dict:
    return response.json()["error"]


# --- Refunds --------------------------------------------------------------------


def test_a_refund_writes_the_refund_and_opens_a_return(client: TestClient, db, scenarios):
    """r2-day-30: a damaged $50.00 knife on day 30. Full refund; $50+ must come back."""
    knife = item_of(db, scenarios, "r2-day-30")
    response = refund(client, knife.id, 5000, "damaged")
    assert response.status_code == 201
    body = response.json()
    assert (body["rule"], body["method"], body["amount_cents"]) == ("R2", "original_payment", 5000)
    assert body["item_refunded_total_cents"] == 5000
    assert body["return"]["status"] == "awaiting"

    db.refresh(knife)
    assert knife.refunded_cents == 5000
    row = db.get(Refund, body["refund_id"])
    assert (row.reason, row.created_at.isoformat()) == ("damaged", "2026-06-01T12:00:00+00:00")
    assert db.get(Return, body["return"]["return_id"]).refund_id == row.id
    audit = db.scalars(select(AuditLog)).one()
    assert (audit.action, audit.entity, audit.entity_id) == ("refund.create", "refunds", row.id)


def test_a_cheap_item_stays_with_the_customer(client: TestClient, db, scenarios):
    kettle = item_of(db, scenarios, "r2-under-50")
    assert refund(client, kettle.id, 4999, "damaged").json()["return"] is None


def test_change_of_mind_is_capped_after_the_fee(client: TestClient, db, scenarios):
    grinder = item_of(db, scenarios, "r3-day-30")
    too_much = refund(client, grinder.id, 11000, "changed_mind", key="a")
    assert too_much.status_code == 422
    assert error(too_much)["details"] == {"amount_cents": 11000, "max_refund_cents": 9900}
    allowed = refund(client, grinder.id, 9900, "changed_mind", key="b")
    assert (allowed.status_code, allowed.json()["rule"]) == (201, "R3")


def test_defective_after_30_days_is_store_credit(client: TestClient, db, scenarios):
    mixer = item_of(db, scenarios, "r5-day-90")
    body = refund(client, mixer.id, 20000, "defective").json()
    assert (body["rule"], body["method"], body["approved_by"]) == ("R5", "store_credit", None)


def test_the_ticket_date_decides_the_window(client: TestClient, db, scenarios):
    """Delivered 31 days before ANCHOR, but the ticket was filed a day earlier: day 30."""
    board = item_of(db, scenarios, "r3-day-31")
    late = refund(client, board.id, 4050, "changed_mind", key="a")
    on_time = refund(client, board.id, 4050, "changed_mind", key="b", as_of="2026-05-31")
    assert (late.status_code, on_time.status_code) == (422, 201)


@pytest.mark.parametrize(
    ("scenario", "sku", "reason", "status", "code"),
    [
        ("r3-day-31", None, "changed_mind", 422, "not_eligible"),
        ("r8-fully-refunded", None, "damaged", 409, "already_refunded"),
        ("r1-not-shipped", "KETTLE", "damaged", 422, "remedy_not_allowed"),
        ("cancelled-already", "TOWELS", "damaged", 422, "not_eligible"),
    ],
)
def test_a_refusal_writes_nothing(client, db, scenarios, scenario, sku, reason, status, code):
    item = item_of(db, scenarios, scenario, sku)
    before = item.refunded_cents
    response = refund(client, item.id, 100, reason)
    assert (response.status_code, error(response)["code"]) == (status, code)
    db.refresh(item)
    assert item.refunded_cents == before
    assert count(db, IdempotencyRecord) == 0
    assert count(db, AuditLog) == 0


def test_r8_partial_refunds_stop_at_what_was_paid(client: TestClient, db, scenarios):
    """r8-partial: 4 mugs at $14.00, one already refunded: $42.00 left."""
    mugs = item_of(db, scenarios, "r8-partial")
    assert (
        refund(client, mugs.id, 2800, "damaged", key="a").json()["item_refunded_total_cents"]
        == 4200
    )
    assert (
        refund(client, mugs.id, 1400, "damaged", key="b").json()["item_refunded_total_cents"]
        == 5600
    )
    response = refund(client, mugs.id, 100, "damaged", key="c")
    assert (response.status_code, error(response)["code"]) == (409, "already_refunded")


def test_over_200_needs_a_manager_and_the_same_key_works_after_approval(
    client: TestClient, db, scenarios
):
    """The R7 flow: refused, the manager approves, the MCP server retries with the same key."""
    machine = item_of(db, scenarios, "espresso-220")
    refused = refund(client, machine.id, 22000, "damaged", key="espresso")
    assert (refused.status_code, error(refused)["code"]) == (403, "approval_required")
    approved = refund(
        client, machine.id, 22000, "damaged", key="espresso", approved_by="Ana (manager)"
    )
    assert approved.status_code == 201
    assert approved.json()["approved_by"] == "Ana (manager)"


def test_r7_counts_the_other_lines_of_the_order(client: TestClient, db, scenarios):
    """r7-two-lines: $110 grinder + $189 Dutch oven. Each is fine alone, not both."""
    grinder = item_of(db, scenarios, "r7-two-lines", "GRINDER")
    oven = item_of(db, scenarios, "r7-two-lines", "DUTCH-OVEN")
    assert refund(client, grinder.id, 11000, "damaged", key="a").status_code == 201
    second = refund(client, oven.id, 18900, "damaged", key="b")
    assert (second.status_code, error(second)["code"]) == (403, "approval_required")
    assert error(second)["details"]["order_refunded_cents"] == 11000


def test_a_retried_refund_pays_once(client: TestClient, db, scenarios):
    knife = item_of(db, scenarios, "r2-day-30")
    first = refund(client, knife.id, 5000, "damaged")
    again = refund(client, knife.id, 5000, "damaged")
    assert again.content == first.content
    assert again.headers["Idempotent-Replayed"] == "true"
    assert count(db, Refund, Refund.order_item_id == knife.id) == 1


@pytest.mark.parametrize(
    "extra",
    [{"rule": "R2"}, {"method": "store_credit"}, {"amount_cents": 0}],
    ids=["rule", "method", "zero-amount"],
)
def test_the_caller_cant_choose_rule_or_method(client: TestClient, db, scenarios, extra):
    knife = item_of(db, scenarios, "r2-day-30")
    body = {"order_item_id": knife.id, "amount_cents": 5000, "reason": "damaged", **extra}
    response = client.post("/v1/refunds", json=body, headers=headers("x"))
    assert (response.status_code, error(response)["code"]) == (400, "validation_error")


def test_refunding_an_unknown_item_is_404(client: TestClient, db):
    response = refund(client, 999_999, 100, "damaged")
    assert (response.status_code, error(response)["details"]) == (404, {"order_item_id": 999_999})


# --- Cancel ---------------------------------------------------------------------


def cancel(client: TestClient, order_id: int, key="c1", **body):
    return client.post(f"/v1/orders/{order_id}/cancel", json=body or None, headers=headers(key))


def test_cancel_refunds_every_line_under_r1(client: TestClient, db, scenarios):
    """r1-not-shipped: a $49.99 kettle and two $14.00 mugs, placed yesterday."""
    order_id = scenarios["r1-not-shipped"].order_id
    response = cancel(client, order_id)
    assert response.status_code == 200
    body = response.json()
    assert body["order"]["status"] == "cancelled"
    assert body["order"]["cancelled_at"] == "2026-06-01T12:00:00Z"
    assert [(r["amount_cents"], r["rule"]) for r in body["refunds"]] == [(4999, "R1"), (2800, "R1")]
    assert body["total_refunded_cents"] == body["order"]["refunded_cents"] == 7799
    assert all(i["remaining_cents"] == 0 for i in body["order"]["items"])
    assert db.scalars(select(AuditLog.action)).all() == ["order.cancel"]


def test_no_body_and_an_empty_body_are_the_same_cancel(client: TestClient, db, scenarios):
    order_id = scenarios["jane-moreno-mug"].order_id
    first = client.post(f"/v1/orders/{order_id}/cancel", headers=headers("c"))
    again = client.post(f"/v1/orders/{order_id}/cancel", json={}, headers=headers("c"))
    assert first.status_code == 200
    assert again.headers["Idempotent-Replayed"] == "true"


@pytest.mark.parametrize(
    ("scenario", "status"), [("r1-already-shipped", "shipped"), ("cancelled-already", "cancelled")]
)
def test_only_an_unshipped_order_can_be_cancelled(client, db, scenarios, scenario, status):
    response = cancel(client, scenarios[scenario].order_id)
    assert response.status_code == 409
    assert error(response) == {
        "code": "order_not_cancellable",
        "message": f"Only an order that hasn't shipped can be cancelled; this one is {status}.",
        "details": {"status": status},
    }


def test_cancelling_over_200_needs_a_manager(client: TestClient, db, scenarios):
    order_id = scenarios["r1-not-shipped"].order_id
    mugs = item_of(db, scenarios, "r1-not-shipped", "MUG")
    db.execute(update(OrderItem).where(OrderItem.id == mugs.id).values(qty=20))  # $280 of mugs
    refused = cancel(client, order_id, key="big")
    assert (refused.status_code, error(refused)["code"]) == (403, "approval_required")
    approved = cancel(client, order_id, key="big", approved_by="Ana (manager)")
    assert approved.status_code == 200
    assert {r["approved_by"] for r in approved.json()["refunds"]} == {"Ana (manager)"}


def test_cancelling_an_unknown_order_is_404(client: TestClient, db):
    assert cancel(client, 999_999).status_code == 404


# --- Replacements ---------------------------------------------------------------


def replace(client: TestClient, order_item_id: int, reason: str, key="p1"):
    body = {"order_item_id": order_item_id, "reason": reason}
    return client.post("/v1/replacements", json=body, headers=headers(key))


def test_a_replacement_opens_a_return_for_a_50_dollar_item(client: TestClient, db, scenarios):
    knife = item_of(db, scenarios, "r2-day-30")
    response = replace(client, knife.id, "damaged")
    assert response.status_code == 201
    body = response.json()
    assert (body["status"], body["rule"]) == ("created", "R2")
    ret = db.get(Return, body["return"]["return_id"])
    assert (ret.replacement_id, ret.refund_id) == (body["replacement_id"], None)
    db.refresh(knife)
    assert knife.refunded_cents == 0  # a replacement moves stock, not money


def test_a_cheap_replacement_needs_no_return(client: TestClient, db, scenarios):
    kettle = item_of(db, scenarios, "r2-under-50")
    assert replace(client, kettle.id, "defective").json()["return"] is None


@pytest.mark.parametrize(
    ("scenario", "reason", "status", "code"),
    [
        ("r3-day-30", "changed_mind", 422, "remedy_not_allowed"),  # R3 is refund only
        ("r4-overdue-10", "not_delivered", 422, "remedy_not_allowed"),  # R4 too
        ("r3-day-31", "damaged", 422, "not_eligible"),
        ("r8-fully-refunded", "damaged", 409, "already_refunded"),
    ],
)
def test_replacements_are_r2_only(client, db, scenarios, scenario, reason, status, code):
    sku = "TEAPOT" if scenario == "r4-overdue-10" else None
    response = replace(client, item_of(db, scenarios, scenario, sku).id, reason)
    assert (response.status_code, error(response)["code"]) == (status, code)
    assert count(db, Replacement) == 0


# --- R9: one remedy per item ---------------------------------------------------


def test_a_second_replacement_is_refused_even_with_a_new_key(client: TestClient, db, scenarios):
    """#46: a new key (another case) used to get a second replacement for the same line."""
    kettle = item_of(db, scenarios, "r2-under-50")
    first = replace(client, kettle.id, "damaged", key="p1")
    again = replace(client, kettle.id, "damaged", key="p2")
    assert (again.status_code, error(again)["code"]) == (409, "already_replaced")
    assert error(again)["details"] == {
        "rule": "R9",
        "replacement_id": first.json()["replacement_id"],
    }
    assert count(db, Replacement) == 1


def test_a_replaced_item_cant_be_refunded(client: TestClient, db, scenarios):
    kettle = item_of(db, scenarios, "r2-under-50")
    replace(client, kettle.id, "damaged")
    response = refund(client, kettle.id, 4999, "damaged")
    assert (response.status_code, error(response)["code"]) == (409, "already_replaced")
    assert count(db, Refund, Refund.order_item_id == kettle.id) == 0
    eligibility = client.get(
        f"/v1/order-items/{kettle.id}/eligibility", params={"reason": "damaged"}, headers=AUTH
    ).json()
    assert (eligibility["eligible"], eligibility["rule"]) == (False, "R9")


def test_a_partly_refunded_item_cant_be_replaced(client: TestClient, db, scenarios):
    """r8-partial: 4 mugs, $14.00 already refunded. A refund of the rest, not a replacement."""
    mugs = item_of(db, scenarios, "r8-partial")
    response = replace(client, mugs.id, "damaged")
    assert (response.status_code, error(response)["code"]) == (422, "remedy_not_allowed")
    assert error(response)["details"]["rule"] == "R9"
    assert count(db, Replacement) == 0
    assert refund(client, mugs.id, 4200, "damaged").status_code == 201


def test_the_database_allows_one_replacement_per_line(db, scenarios):
    """The backstop for a writer that skips policy.py (R9)."""
    kettle = item_of(db, scenarios, "r2-under-50")
    db.add(Replacement(order_item_id=kettle.id, created_at=ANCHOR))
    db.flush()
    db.add(Replacement(order_item_id=kettle.id, created_at=ANCHOR))
    with pytest.raises(IntegrityError, match="ix_replacements_order_item_id"):
        db.flush()


# --- R7 under concurrency: the order row lock -----------------------------------


def test_concurrent_refunds_on_one_order_are_serialized(app: FastAPI, committing, scenarios):
    """Two refunds on r7-two-lines at once: $110 + $189. Only one may pass without a manager.

    The test holds the order's lock itself, waits until both requests are blocked on
    it, then lets go. Without the lock in the code they would never wait, and this
    test fails instead of passing by luck.
    """
    with committing() as session:
        items = {
            sku: item_of(session, scenarios, "r7-two-lines", sku).id
            for sku in ("GRINDER", "DUTCH-OVEN")
        }
    order_id = scenarios["r7-two-lines"].order_id
    results: dict[str, int] = {}

    def send(sku: str, amount: int):
        response = refund(TestClient(app), items[sku], amount, "damaged", key=sku)
        results[sku] = response.status_code

    with committing() as holder, holder.begin():
        holder.execute(select(Order.id).where(Order.id == order_id).with_for_update())
        threads = [
            threading.Thread(target=send, args=("GRINDER", 11000)),
            threading.Thread(target=send, args=("DUTCH-OVEN", 18900)),
        ]
        for thread in threads:
            thread.start()
        with committing() as watcher:
            deadline = time.monotonic() + 5
            while waiting_on_locks(watcher) < 2:
                assert time.monotonic() < deadline, (
                    "the refunds never waited for the order lock",
                    activity(watcher),
                    results,
                )
                time.sleep(0.05)
        # Leaving the block rolls back `holder` and releases the lock.
    for thread in threads:
        thread.join(timeout=10)

    assert sorted(results.values()) == [201, 403]
    with committing() as session:
        refunded = session.scalar(
            select(func.sum(OrderItem.refunded_cents)).where(OrderItem.order_id == order_id)
        )
    assert refunded in (11000, 18900)  # never both: that would be $299 with no manager
