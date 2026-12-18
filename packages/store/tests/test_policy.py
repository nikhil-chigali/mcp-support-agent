"""R1-R9 as pure functions. These need no database.

Two halves: the seed scenarios checked against the outcomes their notes promise
(the same answers the eval tickets will expect), then the edges one at a time.
"""

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from store.models import OrderStatus, RefundMethod
from store.policy import (
    ItemFacts,
    PolicyError,
    Reason,
    Remedy,
    check_eligibility,
    days_since,
    needs_approval,
    plan_cancel,
    plan_refund,
    plan_replacement,
    restocking_fee,
    usd,
)
from store.seed import ANCHOR, build_world
from store.seed.scenarios import PRODUCTS

AS_OF = ANCHOR.date()  # eval tickets are filed at the anchor
PRICES = {p.sku: p.price_cents for p in PRODUCTS}
SCENARIOS = {o.scenario: o for c in build_world().customers for o in c.orders if o.scenario}

D, F, C, N = Reason.DAMAGED, Reason.DEFECTIVE, Reason.CHANGED_MIND, Reason.NOT_DELIVERED


def scenario_facts(key: str, line: int = 0) -> ItemFacts:
    """ItemFacts for one line of a seed scenario, as the API will read them."""
    order = SCENARIOS[key]
    item = order.lines[line]
    return ItemFacts(
        order_status=order.timeline.status,
        delivered_at=order.timeline.delivered_at,
        expected_by=order.timeline.expected_by,
        unit_price_cents=PRICES[item.sku],
        qty=item.qty,
        refunded_cents=sum(r.amount_cents for r in item.prior_refunds),
        order_refunded_cents=sum(
            r.amount_cents for each in order.lines for r in each.prior_refunds
        ),
    )


def delivered(days_ago: int, price: int = 5000, qty: int = 1, **kw) -> ItemFacts:
    return ItemFacts(
        OrderStatus.DELIVERED,
        delivered_at=ANCHOR - timedelta(days=days_ago),
        expected_by=AS_OF,
        unit_price_cents=price,
        qty=qty,
        **kw,
    )


def shipped(status: OrderStatus = OrderStatus.SHIPPED, overdue: int = 0) -> ItemFacts:
    return ItemFacts(status, None, AS_OF - timedelta(days=overdue), 3000, 1)


# --- The seed scenarios: the answer key the eval tickets will share -------------

# (scenario, reason, eligible, rule, max_refund_cents, needs_manager)
SCENARIO_OUTCOMES = [
    ("r1-not-shipped", D, True, "R1", 4999, False),
    ("r1-already-shipped", N, False, "R4", 0, False),
    ("cancelled-already", C, False, None, 0, False),
    ("r2-day-30", D, True, "R2", 5000, False),
    ("r2-under-50", D, True, "R2", 4999, False),
    ("day-31-skillet", D, False, "R6", 0, False),
    ("day-31-skillet", F, True, "R5", 6400, False),
    ("r3-day-30", C, True, "R3", 9900, False),
    ("r3-day-31", C, False, "R6", 0, False),
    ("espresso-220", C, True, "R3", 19800, False),
    ("espresso-220", D, True, "R2", 22000, True),
    ("r4-overdue-10", N, True, "R4", 3800, False),
    ("r4-overdue-9", N, False, "R4", 0, False),
    ("lost", N, True, "R4", 6400, False),
    ("r5-day-90", F, True, "R5", 20000, False),
    ("r5-day-91", F, False, "R6", 0, False),
    ("r7-over-200", D, True, "R2", 34900, True),
    ("r7-two-units", D, True, "R2", 37800, True),
    ("r8-fully-refunded", D, False, "R8", 0, False),
    ("r8-partial", D, True, "R2", 4200, False),
    ("jane-okafor-teapot", C, True, "R3", 3420, False),
    ("jane-okafor-towels", D, True, "R2", 1800, False),
    ("jane-lindqvist-kettle", D, True, "R2", 4999, False),
    ("jane-moreno-mug", C, True, "R1", 1400, False),
    ("r7-two-lines", D, True, "R2", 11000, False),
]


@pytest.mark.parametrize(
    ("scenario", "reason", "eligible", "rule", "max_refund", "manager"), SCENARIO_OUTCOMES
)
def test_seed_scenarios_get_the_outcome_their_notes_promise(
    scenario, reason, eligible, rule, max_refund, manager
):
    result = check_eligibility(scenario_facts(scenario), reason, AS_OF)
    assert (result.eligible, result.rule, result.max_refund_cents) == (eligible, rule, max_refund)
    assert result.requires_manager_approval is manager


def test_every_seed_scenario_has_an_expected_outcome():
    assert {row[0] for row in SCENARIO_OUTCOMES} == set(SCENARIOS)


# --- Day counting -----------------------------------------------------------------


def test_days_are_utc_calendar_days_with_delivery_as_day_0():
    late_evening_new_york = datetime(2026, 5, 1, 21, 30, tzinfo=timezone(timedelta(hours=-5)))
    # 21:30 in New York is 02:30 UTC on May 2, so May 2 is day 0.
    assert days_since(late_evening_new_york, date(2026, 5, 2)) == 0
    assert days_since(late_evening_new_york, date(2026, 6, 1)) == 30


def test_a_ticket_dated_before_delivery_is_invalid():
    with pytest.raises(PolicyError) as error:
        check_eligibility(delivered(days_ago=-1), D, AS_OF)
    assert error.value.code == "validation_error"
    assert error.value.details["as_of"] == AS_OF.isoformat()


@pytest.mark.parametrize(
    ("days_ago", "reason", "rule"),
    [
        (0, D, "R2"),
        (30, F, "R2"),
        (31, F, "R5"),
        (90, F, "R5"),
        (91, F, "R6"),
        (31, D, "R6"),
        (0, C, "R3"),
        (31, C, "R6"),
    ],
)
def test_window_boundaries(days_ago, reason, rule):
    assert check_eligibility(delivered(days_ago), reason, AS_OF).rule == rule


# --- R1-R6 details ------------------------------------------------------------------


def test_r2_return_threshold_is_the_unit_price():
    # Four $14 mugs come to $56, but one mug is $14: no return.
    assert not check_eligibility(delivered(5, price=1400, qty=4), D, AS_OF).return_required
    assert check_eligibility(delivered(5, price=5000), D, AS_OF).return_required
    assert not check_eligibility(delivered(5, price=4999), D, AS_OF).return_required


def test_r2_offers_refund_or_replacement():
    result = check_eligibility(delivered(5), D, AS_OF)
    assert result.remedies == (Remedy.REFUND, Remedy.REPLACEMENT)


def test_r3_fee_rounds_down_in_the_customers_favor():
    assert restocking_fee(4999) == 499
    result = check_eligibility(delivered(5, price=4999), C, AS_OF)
    assert (result.restocking_fee_cents, result.max_refund_cents) == (499, 4500)
    assert result.return_required


def test_r5_pays_store_credit_with_no_return():
    result = check_eligibility(delivered(45), F, AS_OF)
    assert result.method is RefundMethod.STORE_CREDIT
    assert not result.return_required


def test_r4_starts_on_day_10_after_expected_by():
    assert check_eligibility(shipped(overdue=10), N, AS_OF).eligible
    waiting = check_eligibility(shipped(overdue=9), N, AS_OF)
    assert not waiting.eligible
    assert str(AS_OF + timedelta(days=1)) in waiting.explanation


def test_r4_lost_qualifies_at_once():
    assert check_eligibility(shipped(OrderStatus.LOST, overdue=-5), N, AS_OF).rule == "R4"


@pytest.mark.parametrize("status", [OrderStatus.SHIPPED, OrderStatus.LOST])
def test_an_undelivered_item_cant_be_damaged_or_returned(status):
    result = check_eligibility(shipped(status), D, AS_OF)
    assert (result.eligible, result.rule) == (False, None)


def test_a_delivered_item_cant_be_claimed_as_not_delivered():
    result = check_eligibility(delivered(5), N, AS_OF)
    assert (result.eligible, result.rule) == (False, None)


def test_explanation_mentions_a_partial_refund():
    result = check_eligibility(delivered(5, price=1400, qty=4, refunded_cents=1400), D, AS_OF)
    assert "$14.00 of $56.00 was already refunded" in result.explanation


# --- plan_refund: what the write endpoint will call ----------------------------------


def test_plan_refund_takes_rule_and_method_from_the_policy():
    plan = plan_refund(delivered(45), F, AS_OF, 3000)
    assert (plan.rule, plan.method, plan.amount_cents) == ("R5", RefundMethod.STORE_CREDIT, 3000)
    assert not plan.return_required


def test_plan_refund_rejects_more_than_the_maximum():
    with pytest.raises(PolicyError) as error:
        plan_refund(delivered(5, price=4999), C, AS_OF, 4501)
    assert error.value.code == "amount_exceeds_max"
    assert error.value.details["max_refund_cents"] == 4500


def test_plan_refund_r8_already_refunded():
    with pytest.raises(PolicyError) as error:
        plan_refund(scenario_facts("r8-fully-refunded"), D, AS_OF, 100)
    assert error.value.code == "already_refunded"


def test_plan_refund_r6_not_eligible_names_the_rule():
    with pytest.raises(PolicyError) as error:
        plan_refund(delivered(31), C, AS_OF, 100)
    assert (error.value.code, error.value.details["rule"]) == ("not_eligible", "R6")


def test_plan_refund_on_an_unshipped_order_points_to_cancel():
    with pytest.raises(PolicyError) as error:
        plan_refund(scenario_facts("r1-not-shipped"), D, AS_OF, 100)
    assert error.value.code == "remedy_not_allowed"
    assert error.value.details["remedies"] == ["cancel"]


def test_plan_refund_needs_a_positive_amount():
    with pytest.raises(ValueError):
        plan_refund(delivered(5), D, AS_OF, 0)


# --- R7: per order, running total ------------------------------------------------------


def test_r7_threshold_is_over_200_not_at_200():
    assert not needs_approval(0, 20000)
    assert needs_approval(0, 20001)
    assert needs_approval(19000, 1001)


def test_r7_approval_unblocks_the_refund():
    facts = scenario_facts("r7-over-200")
    with pytest.raises(PolicyError) as error:
        plan_refund(facts, D, AS_OF, 34900)
    assert error.value.code == "approval_required"
    assert error.value.details == {
        "order_refunded_cents": 0,
        "amount_cents": 34900,
        "threshold_cents": 20000,
    }
    assert plan_refund(facts, D, AS_OF, 34900, approved_by="Dana (manager)").approved_by


def test_r7_splitting_one_line_is_caught():
    # Two $189 Dutch ovens on one line, refunded one at a time.
    first = scenario_facts("r7-two-units")
    assert plan_refund(first, D, AS_OF, 18900).approved_by is None
    second = ItemFacts(**{**first.__dict__, "refunded_cents": 18900, "order_refunded_cents": 18900})
    with pytest.raises(PolicyError) as error:
        plan_refund(second, D, AS_OF, 18900)
    assert error.value.code == "approval_required"


def test_r7_spreading_across_lines_is_caught():
    # Grinder ($110) refunded first; the Dutch oven ($189) on the same order crosses $200.
    assert plan_refund(scenario_facts("r7-two-lines", 0), D, AS_OF, 11000)
    oven = ItemFacts(
        **{**scenario_facts("r7-two-lines", 1).__dict__, "order_refunded_cents": 11000}
    )
    assert check_eligibility(oven, D, AS_OF).requires_manager_approval
    with pytest.raises(PolicyError) as error:
        plan_refund(oven, D, AS_OF, 18900)
    assert error.value.code == "approval_required"


# --- Replacements and cancels ------------------------------------------------------------


def test_replacement_is_an_r2_remedy_only():
    plan = plan_replacement(delivered(5, price=6400), D, AS_OF)
    assert (plan.rule, plan.return_required) == ("R2", True)
    with pytest.raises(PolicyError) as error:
        plan_replacement(delivered(5), C, AS_OF)
    assert error.value.code == "remedy_not_allowed"
    with pytest.raises(PolicyError) as error:
        plan_replacement(delivered(31), D, AS_OF)
    assert error.value.code == "not_eligible"


# --- R9: one remedy per item ----------------------------------------------------------


@pytest.mark.parametrize("reason", list(Reason))
def test_r9_a_replaced_item_is_not_eligible_for_anything(reason):
    result = check_eligibility(delivered(5, replacement_id=3), reason, AS_OF)
    assert (result.eligible, result.rule, result.remedies) == (False, "R9", ())
    assert "Already replaced (replacement 3)" in result.explanation


@pytest.mark.parametrize("plan", ["refund", "replacement"])
def test_r9_a_replaced_item_gets_no_refund_and_no_second_replacement(plan):
    facts = delivered(5, replacement_id=3)
    with pytest.raises(PolicyError) as error:
        if plan == "refund":
            plan_refund(facts, D, AS_OF, 1000)
        else:
            plan_replacement(facts, D, AS_OF)
    assert error.value.code == "already_replaced"
    assert error.value.details == {"rule": "R9", "replacement_id": 3}


def test_r9_a_partly_refunded_item_can_be_refunded_but_not_replaced():
    facts = delivered(5, price=1400, qty=4, refunded_cents=1400)  # r8-partial's mugs
    result = check_eligibility(facts, D, AS_OF)
    assert (result.rule, result.remedies, result.max_refund_cents) == ("R2", (Remedy.REFUND,), 4200)
    assert "no replacement (R9)" in result.explanation
    assert plan_refund(facts, D, AS_OF, 4200).rule == "R2"
    with pytest.raises(PolicyError) as error:
        plan_replacement(facts, D, AS_OF)
    assert error.value.code == "remedy_not_allowed"
    assert error.value.details == {"rule": "R9", "remedies": ["refund"]}
    assert "$14.00 of this item was already refunded" in error.value.message


def test_r9_a_partly_refunded_item_outside_r2_is_refused_as_before():
    """R5 never offers a replacement, refunded or not: the message names R5, not R9."""
    with pytest.raises(PolicyError) as error:
        plan_replacement(delivered(40, refunded_cents=1000), F, AS_OF)
    assert (error.value.code, error.value.details["rule"]) == ("remedy_not_allowed", "R5")


def test_cancel_refunds_what_is_left_on_every_line():
    plan = plan_cancel(OrderStatus.PLACED, {1: 4999, 2: 2800, 3: 0}, order_refunded_cents=0)
    assert (plan.rule, plan.refunds, plan.total_cents) == ("R1", {1: 4999, 2: 2800}, 7799)


def test_cancel_after_shipping_is_refused():
    with pytest.raises(PolicyError) as error:
        plan_cancel(OrderStatus.SHIPPED, {1: 4999}, order_refunded_cents=0)
    assert (error.value.code, error.value.details) == (
        "order_not_cancellable",
        {"status": "shipped"},
    )


def test_cancel_over_200_needs_a_manager():
    with pytest.raises(PolicyError) as error:
        plan_cancel(OrderStatus.PLACED, {1: 22000}, order_refunded_cents=0)
    assert error.value.code == "approval_required"
    plan = plan_cancel(OrderStatus.PLACED, {1: 22000}, 0, approved_by="Dana (manager)")
    assert plan.approved_by == "Dana (manager)"


def test_usd_formats_cents():
    assert (usd(5), usd(4999), usd(20000)) == ("$0.05", "$49.99", "$200.00")


def test_anchor_is_utc():
    assert ANCHOR.tzinfo is UTC
