"""The refund policy text: complete, numbers from policy.py, served at /v1/policy/refunds."""

import re

import pytest
from fastapi.testclient import TestClient

from store import policy
from store.policy_text import render_refund_policy

from .conftest import AUTH


def test_every_rule_has_a_section():
    headings = re.findall(r"^## (R\d) · ", render_refund_policy(), flags=re.MULTILINE)
    assert headings == [f"R{n}" for n in range(1, 10)]


def test_the_numbers_match_the_rules():
    text = render_refund_policy()
    assert "within 30 days" in text
    assert "31 to 90 days" in text
    assert "10 days past its expected delivery date" in text
    assert "10% restocking fee" in text
    assert "$50.00 or more each" in text
    assert "over $200.00" in text


@pytest.mark.parametrize(
    ("constant", "value", "expected"),
    [
        ("REFUND_WINDOW_DAYS", 45, "within 45 days"),
        ("STORE_CREDIT_WINDOW_DAYS", 120, "31 to 120 days"),
        ("NOT_DELIVERED_GRACE_DAYS", 14, "14 days past"),
        ("RESTOCKING_FEE_PERCENT", 15, "15% restocking fee"),
        ("RETURN_THRESHOLD_CENTS", 7500, "$75.00 or more each"),
        ("APPROVAL_THRESHOLD_CENTS", 50000, "over $500.00"),
    ],
)
def test_changing_a_rule_changes_the_text(monkeypatch, constant, value, expected):
    """The text is rendered from policy.py, so it can't drift from the enforced rules."""
    monkeypatch.setattr(policy, constant, value)
    assert expected in render_refund_policy()


def test_explanations_follow_the_constants_too(monkeypatch):
    monkeypatch.setattr(policy, "RESTOCKING_FEE_PERCENT", 15)
    assert policy.restocking_fee(10000) == 1500


# --- The route ------------------------------------------------------------------


def test_the_route_serves_the_markdown(client: TestClient):
    response = client.get("/v1/policy/refunds", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {"markdown": render_refund_policy()}


def test_the_route_needs_a_key(client: TestClient):
    assert client.get("/v1/policy/refunds").status_code == 401
