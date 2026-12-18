"""GET /v1/order-items/{id}/eligibility against the seed scenarios, with the clock at ANCHOR.

policy.py has its own exhaustive tests; these check the wiring: the right facts
are read (including refunds elsewhere on the order, for R7), as_of defaults to the
store clock, and the answer comes back in the contract's shape.
"""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import update

from store.api.deps import get_now
from store.api.settings import ApiSettings
from store.models import OrderItem
from store.seed import ANCHOR

from .conftest import AUTH

pytestmark = pytest.mark.usefixtures("db")


def item_id(client: TestClient, scenarios, key: str, sku: str | None = None) -> int:
    order = client.get(f"/v1/orders/{scenarios[key].order_id}", headers=AUTH).json()
    items = [i for i in order["items"] if sku is None or i["sku"] == sku]
    assert len(items) == 1, f"{key}: say which sku"
    return items[0]["id"]


def check(client: TestClient, order_item_id: int, reason: str, **params):
    return client.get(
        f"/v1/order-items/{order_item_id}/eligibility",
        params={"reason": reason, **params},
        headers=AUTH,
    )


def eligibility(client, scenarios, key: str, reason: str, sku: str | None = None, **params):
    response = check(client, item_id(client, scenarios, key, sku), reason, **params)
    assert response.status_code == 200, response.json()
    return response.json()


# --- The answer, scenario by scenario -------------------------------------------


def test_change_of_mind_on_day_30_has_the_full_shape(client: TestClient, scenarios):
    order_item_id = item_id(client, scenarios, "r3-day-30")
    body = check(client, order_item_id, "changed_mind").json()
    explanation = body.pop("explanation")
    assert body == {
        "order_item_id": order_item_id,
        "reason": "changed_mind",
        "as_of": "2026-06-01",  # defaulted from the frozen clock
        "eligible": True,
        "rule": "R3",
        "remedies": ["refund"],
        "method": "original_payment",
        "paid_cents": 11000,
        "already_refunded_cents": 0,
        "restocking_fee_cents": 1100,
        "max_refund_cents": 9900,
        "return_required": True,
        "requires_manager_approval": False,
    }
    assert "30 days later" in explanation


@pytest.mark.parametrize(
    ("key", "reason", "rule", "max_refund", "remedies"),
    [
        ("r3-day-31", "changed_mind", "R6", 0, []),
        ("r2-day-30", "damaged", "R2", 5000, ["refund", "replacement"]),
        ("day-31-skillet", "damaged", "R6", 0, []),
        ("day-31-skillet", "defective", "R5", 6400, ["refund"]),
        ("r4-overdue-10", "not_delivered", "R4", 3800, ["refund"]),
        ("lost", "not_delivered", "R4", 6400, ["refund"]),
        ("r8-partial", "damaged", "R2", 4200, ["refund"]),  # partly refunded: no replacement (R9)
        ("r1-not-shipped", "damaged", "R1", 4999, ["cancel"]),
    ],
)
def test_each_rule_reaches_the_api(client, scenarios, key, reason, rule, max_refund, remedies):
    sku = {"r4-overdue-10": "TEAPOT", "r1-not-shipped": "KETTLE"}.get(key)
    body = eligibility(client, scenarios, key, reason, sku)
    assert (body["rule"], body["max_refund_cents"], body["remedies"]) == (
        rule,
        max_refund,
        remedies,
    )
    assert body["eligible"] is (rule != "R6")


def test_r4_one_day_too_early_is_ineligible_under_r4(client, scenarios):
    body = eligibility(client, scenarios, "r4-overdue-9", "not_delivered")
    assert (body["eligible"], body["rule"]) == (False, "R4")


def test_a_fully_refunded_item_is_ineligible_not_an_error(client, scenarios):
    body = eligibility(client, scenarios, "r8-fully-refunded", "damaged")
    assert (body["eligible"], body["rule"]) == (False, "R8")
    assert (body["already_refunded_cents"], body["max_refund_cents"]) == (11000, 0)
    assert body["method"] is None


def test_store_credit_on_day_90(client, scenarios):
    body = eligibility(client, scenarios, "r5-day-90", "defective")
    assert (body["rule"], body["method"], body["max_refund_cents"]) == ("R5", "store_credit", 20000)
    assert body["requires_manager_approval"] is False  # exactly $200 is not over it


def test_the_return_threshold_is_50_dollars_per_unit(client, scenarios):
    assert eligibility(client, scenarios, "r2-under-50", "damaged")["return_required"] is False
    assert eligibility(client, scenarios, "r2-day-30", "damaged")["return_required"] is True


def test_the_espresso_machine_needs_a_manager_only_without_the_fee(client, scenarios):
    damaged = eligibility(client, scenarios, "espresso-220", "damaged")
    changed = eligibility(client, scenarios, "espresso-220", "changed_mind")
    assert (damaged["max_refund_cents"], damaged["requires_manager_approval"]) == (22000, True)
    assert (changed["max_refund_cents"], changed["requires_manager_approval"]) == (19800, False)


def test_r7_counts_refunds_on_other_lines_of_the_order(client, scenarios, db):
    """r7-two-lines: grinder $110 + Dutch oven $189. Alone, each is under $200."""
    oven = item_id(client, scenarios, "r7-two-lines", "DUTCH-OVEN")
    assert check(client, oven, "damaged").json()["requires_manager_approval"] is False

    grinder = item_id(client, scenarios, "r7-two-lines", "GRINDER")
    db.execute(update(OrderItem).where(OrderItem.id == grinder).values(refunded_cents=11000))
    assert check(client, oven, "damaged").json()["requires_manager_approval"] is True


# --- as_of ----------------------------------------------------------------------


def test_an_earlier_as_of_is_judged_on_that_day(client, scenarios):
    """The board was delivered 31 days before ANCHOR; a ticket filed a day earlier is day 30."""
    body = eligibility(client, scenarios, "r3-day-31", "changed_mind", as_of="2026-05-31")
    assert (body["as_of"], body["rule"], body["eligible"]) == ("2026-05-31", "R3", True)


def test_as_of_before_the_delivery_is_a_validation_error(client, scenarios):
    response = check(client, item_id(client, scenarios, "r3-day-31"), "damaged", as_of="2026-04-30")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_error"
    assert response.json()["error"]["details"]["delivered_on"] == "2026-05-01"


def test_as_of_after_the_store_clock_is_refused(client, scenarios):
    response = check(client, item_id(client, scenarios, "r3-day-30"), "damaged", as_of="2026-06-02")
    assert response.status_code == 400
    assert response.json()["error"]["details"] == {"as_of": "2026-06-02", "today": "2026-06-01"}


# --- Bad requests ---------------------------------------------------------------


def test_an_unknown_item_is_404(client: TestClient):
    response = check(client, 999_999, "damaged")
    assert response.status_code == 404
    assert response.json()["error"]["details"] == {"order_item_id": 999_999}


@pytest.mark.parametrize("params", [{"reason": "bored"}, {}], ids=["unknown", "missing"])
def test_reason_must_be_one_of_the_four(client: TestClient, scenarios, params):
    order_item_id = item_id(client, scenarios, "r3-day-30")
    response = client.get(
        f"/v1/order-items/{order_item_id}/eligibility", params=params, headers=AUTH
    )
    assert response.status_code == 400
    assert response.json()["error"]["details"]["errors"][0]["loc"] == ["query", "reason"]


# --- The clock ------------------------------------------------------------------


def test_the_clock_is_frozen_when_set():
    assert get_now(ApiSettings(frozen_now=ANCHOR)) == ANCHOR


def test_the_clock_is_real_utc_when_not_set(monkeypatch):
    monkeypatch.delenv("STORE_FROZEN_NOW", raising=False)
    now = get_now(ApiSettings())
    assert now.tzinfo is not None
    assert abs(now - datetime.now(UTC)) < timedelta(seconds=5)


def test_frozen_now_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("STORE_FROZEN_NOW", "2026-06-01T12:00:00Z")
    assert ApiSettings().frozen_now == ANCHOR


def test_frozen_now_needs_a_timezone():
    with pytest.raises(ValidationError, match="needs a timezone"):
        ApiSettings(frozen_now=datetime(2026, 6, 1, 12))
