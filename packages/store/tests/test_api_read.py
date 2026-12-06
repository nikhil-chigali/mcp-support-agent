"""The read-only routes against the seeded store_test: customers and orders.

Orders are looked up by scenario (see store/seed/scenarios.py), so each test names
the situation it checks. The `db` fixture rolls back after each test.
"""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from store.models import Ticket

from .conftest import AUTH

pytestmark = pytest.mark.usefixtures("db")


def get(client: TestClient, url: str, **params):
    return client.get(url, params=params, headers=AUTH)


def error(response) -> dict:
    return response.json()["error"]


# --- Find customers -------------------------------------------------------------


def test_find_by_email_ignores_case(client: TestClient):
    response = get(client, "/v1/customers", email="  JMoreno@Example.ORG ")
    assert response.status_code == 200
    assert [c["name"] for c in response.json()["customers"]] == ["Jane Moreno"]


def test_an_unknown_email_is_an_empty_list_not_an_error(client: TestClient):
    response = get(client, "/v1/customers", email="nobody@example.com")
    assert response.status_code == 200
    assert response.json() == {"customers": []}


def test_a_first_name_finds_all_three_janes_sorted_by_name(client: TestClient):
    response = get(client, "/v1/customers", name="jane")
    assert [c["name"] for c in response.json()["customers"]] == [
        "Jane Lindqvist",
        "Jane Moreno",
        "Jane Okafor",
    ]


def test_a_partial_surname_matches(client: TestClient):
    response = get(client, "/v1/customers", name="OKAF")
    assert [c["email"] for c in response.json()["customers"]] == ["jane.okafor@example.com"]


def test_like_wildcards_in_the_name_are_literal(client: TestClient):
    # Unescaped, "_a" would match every name with an "a" after any first character.
    assert get(client, "/v1/customers", name="_a").json() == {"customers": []}
    assert get(client, "/v1/customers", name="%%").json() == {"customers": []}


@pytest.mark.parametrize(
    "params",
    [{}, {"email": "jmoreno@example.org", "name": "jane"}],
    ids=["neither", "both"],
)
def test_send_exactly_one_of_email_or_name(client: TestClient, params):
    response = get(client, "/v1/customers", **params)
    assert response.status_code == 400
    assert error(response)["message"] == "Send exactly one of email or name."


def test_a_one_letter_name_is_a_validation_error(client: TestClient):
    response = get(client, "/v1/customers", name="j")
    assert response.status_code == 400
    assert error(response)["code"] == "validation_error"
    assert error(response)["details"]["errors"][0]["loc"] == ["query", "name"]


# --- One customer ---------------------------------------------------------------


def test_get_customer(client: TestClient, scenarios):
    found = get(client, "/v1/customers", email=scenarios["r8-partial"].email).json()
    customer_id = found["customers"][0]["id"]
    response = get(client, f"/v1/customers/{customer_id}")
    assert response.status_code == 200
    assert response.json()["name"] == "Arjun Mehta"


def test_an_unknown_customer_is_404_with_the_id(client: TestClient):
    response = get(client, "/v1/customers/9999")
    assert response.status_code == 404
    assert error(response) == {
        "code": "not_found",
        "message": "No customer with id 9999.",
        "details": {"customer_id": 9999},
    }


def test_a_non_numeric_id_is_a_validation_error(client: TestClient):
    response = get(client, "/v1/customers/abc")
    assert response.status_code == 400
    assert error(response)["code"] == "validation_error"


def test_real_routes_need_a_key(client: TestClient):
    assert client.get("/v1/customers/1").status_code == 401


# --- Order lists ----------------------------------------------------------------


def customer_id_of(client: TestClient, email: str) -> int:
    return get(client, "/v1/customers", email=email).json()["customers"][0]["id"]


def test_orders_are_listed_newest_first(client: TestClient, scenarios):
    jane = customer_id_of(client, scenarios["jane-okafor-teapot"].email)
    orders = get(client, "/v1/orders", customer_id=jane).json()["orders"]
    assert [o["id"] for o in orders] == [
        scenarios["jane-okafor-teapot"].order_id,  # delivered 3 days before ANCHOR
        scenarios["jane-okafor-towels"].order_id,  # delivered 14 days before
    ]
    assert [i["sku"] for i in orders[0]["items"]] == ["TEAPOT"]


def test_order_summary_totals(client: TestClient, scenarios):
    omar = customer_id_of(client, scenarios["r1-not-shipped"].email)
    (order,) = get(client, "/v1/orders", customer_id=omar).json()["orders"]
    assert order["status"] == "placed"
    assert order["total_cents"] == 4999 + 2 * 1400
    assert order["refunded_cents"] == 0
    assert [(i["sku"], i["qty"]) for i in order["items"]] == [("KETTLE", 1), ("MUG", 2)]


def test_filter_orders_by_status(client: TestClient, scenarios):
    jane = customer_id_of(client, scenarios["jane-okafor-teapot"].email)
    assert (
        len(get(client, "/v1/orders", customer_id=jane, status="delivered").json()["orders"]) == 2
    )
    assert get(client, "/v1/orders", customer_id=jane, status="placed").json() == {"orders": []}


def test_an_unknown_status_is_a_validation_error(client: TestClient):
    response = get(client, "/v1/orders", customer_id=1, status="teleported")
    assert response.status_code == 400


def test_listing_orders_needs_a_customer_id(client: TestClient):
    response = get(client, "/v1/orders")
    assert response.status_code == 400
    assert error(response)["details"]["errors"][0]["loc"] == ["query", "customer_id"]


def test_listing_orders_of_an_unknown_customer_is_404(client: TestClient):
    response = get(client, "/v1/orders", customer_id=9999)
    assert response.status_code == 404
    assert error(response)["details"] == {"customer_id": 9999}


# --- One order ------------------------------------------------------------------


def test_order_detail_shows_what_is_left_to_refund(client: TestClient, scenarios):
    """r8-partial: 4 mugs at $14.00, one already refunded."""
    order = get(client, f"/v1/orders/{scenarios['r8-partial'].order_id}").json()
    (item,) = order["items"]
    assert item["qty"] == 4
    assert item["paid_cents"] == 5600
    assert item["refunded_cents"] == 1400
    assert item["remaining_cents"] == 4200
    (refund,) = order["refunds"]
    assert refund["order_item_id"] == item["id"]
    assert refund["order_id"] == order["id"]
    assert (refund["amount_cents"], refund["rule"], refund["method"]) == (
        1400,
        "R2",
        "original_payment",
    )
    assert order["returns"] == []
    assert order["replacements"] == []


def test_order_detail_includes_returns(client: TestClient, scenarios):
    order = get(client, f"/v1/orders/{scenarios['r8-fully-refunded'].order_id}").json()
    (item,) = order["items"]
    assert item["remaining_cents"] == 0
    (refund,) = order["refunds"]
    (ret,) = order["returns"]
    assert ret["refund_id"] == refund["id"]
    assert ret["status"] == "received"


def test_a_cancelled_order_is_fully_refunded(client: TestClient, scenarios):
    order = get(client, f"/v1/orders/{scenarios['cancelled-already'].order_id}").json()
    assert order["status"] == "cancelled"
    assert order["cancelled_at"] is not None
    assert order["refunded_cents"] == order["total_cents"] == 1800 + 1250
    assert {r["rule"] for r in order["refunds"]} == {"R1"}


def test_an_unknown_order_is_404(client: TestClient):
    response = get(client, "/v1/orders/9999")
    assert response.status_code == 404
    assert error(response)["details"] == {"order_id": 9999}


# --- History --------------------------------------------------------------------


def test_history_collects_orders_and_refunds(client: TestClient, scenarios):
    ines = customer_id_of(client, scenarios["r8-fully-refunded"].email)
    history = get(client, f"/v1/customers/{ines}/history").json()
    assert history["customer"]["name"] == "Ines Duarte"
    assert [o["id"] for o in history["orders"]] == [scenarios["r8-fully-refunded"].order_id]
    assert [r["amount_cents"] for r in history["refunds"]] == [11000]
    assert history["tickets"] == []


def test_history_matches_tickets_by_email_ignoring_case(client: TestClient, db, scenarios):
    db.add(
        Ticket(
            customer_email="Ines.Duarte@Example.com",
            subject="Grinder",
            body="Any update on my refund?",
            created_at=datetime(2026, 6, 1, 9, tzinfo=UTC),
        )
    )
    db.flush()
    ines = customer_id_of(client, scenarios["r8-fully-refunded"].email)
    (ticket,) = get(client, f"/v1/customers/{ines}/history").json()["tickets"]
    assert ticket["subject"] == "Grinder"
    assert ticket["status"] == "open"


def test_history_of_an_unknown_customer_is_404(client: TestClient):
    assert get(client, "/v1/customers/9999/history").status_code == 404
