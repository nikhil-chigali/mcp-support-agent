"""The OpenAPI spec matches the Store design contract. No database or server needed.

These check the spec as a client sees it (store_client.py is written against it),
not the handlers: every endpoint exists, the right headers are required, every
error is the envelope, and every code the policy raises is a known API code.
"""

import ast
import inspect
from pathlib import Path
from typing import Any

import pytest

from store import policy
from store.api.app import create_app
from store.api.errors import ERRORS, ErrorCode
from store.api.openapi import render

# The Store design endpoint table, exactly.
ENDPOINTS = {
    ("get", "/v1/customers"),
    ("get", "/v1/customers/{customer_id}"),
    ("get", "/v1/customers/{customer_id}/history"),
    ("get", "/v1/orders"),
    ("get", "/v1/orders/{order_id}"),
    ("get", "/v1/order-items/{order_item_id}/eligibility"),
    ("post", "/v1/orders/{order_id}/cancel"),
    ("post", "/v1/refunds"),
    ("post", "/v1/replacements"),
    ("get", "/v1/tickets"),
    ("get", "/v1/tickets/{ticket_id}"),
    ("post", "/v1/tickets/{ticket_id}/messages"),
    ("post", "/v1/tickets/{ticket_id}/escalate"),
    ("post", "/v1/tickets/{ticket_id}/resolve"),
    ("get", "/v1/policy/refunds"),
    ("get", "/health"),
    ("post", "/v1/admin/reset"),
}

# POSTs that create something take an Idempotency-Key (Store design, Conventions).
IDEMPOTENT = {
    ("post", "/v1/orders/{order_id}/cancel"),
    ("post", "/v1/refunds"),
    ("post", "/v1/replacements"),
    ("post", "/v1/tickets/{ticket_id}/messages"),
}


@pytest.fixture(scope="module")
def spec() -> dict[str, Any]:
    return create_app().openapi()


def operations(spec: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(method, path): op for path, ops in spec["paths"].items() for method, op in ops.items()}


def headers(op: dict[str, Any]) -> dict[str, bool]:
    return {
        p["name"]: p.get("required", False) for p in op.get("parameters", []) if p["in"] == "header"
    }


def test_endpoints_match_the_store_design(spec):
    assert set(operations(spec)) == ENDPOINTS


def test_every_v1_route_needs_an_api_key(spec):
    for (_, path), op in operations(spec).items():
        assert bool(op.get("security")) == path.startswith("/v1"), path


def test_writes_require_case_id_and_idempotency_key(spec):
    for (method, path), op in operations(spec).items():
        if method != "post" or path == "/v1/admin/reset":
            continue
        assert headers(op).get("X-Case-Id") is True, path
        assert headers(op).get("Idempotency-Key", False) is ((method, path) in IDEMPOTENT), path


def test_every_error_response_is_the_envelope(spec):
    envelope = "#/components/schemas/ErrorEnvelope"
    for key, op in operations(spec).items():
        for status, response in op["responses"].items():
            if int(status) < 400:
                continue
            schema = response["content"]["application/json"]["schema"]
            assert schema == {"$ref": envelope}, (key, status)


def test_fastapis_default_422_is_gone(spec):
    assert "HTTPValidationError" not in spec["components"]["schemas"]
    for key, op in operations(spec).items():
        if "422" in op["responses"]:
            examples = op["responses"]["422"]["content"]["application/json"]["examples"]
            assert set(examples) <= {"not_eligible", "amount_exceeds_max", "remedy_not_allowed"}, (
                key
            )


def test_the_spec_lists_every_error_code(spec):
    listed = set(spec["components"]["schemas"]["ErrorCode"]["enum"])
    assert listed == {code.value for code in ErrorCode}
    assert set(ERRORS) == set(ErrorCode)


def outcomes(node: ast.expr) -> set[str]:
    """The strings an expression can evaluate to: "a" or `"a" if cond else "b"`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.IfExp):
        return outcomes(node.body) | outcomes(node.orelse)
    raise AssertionError(f"can't read a PolicyError code from {ast.unparse(node)}")


def policy_error_codes() -> set[str]:
    """Every string policy.py can pass as PolicyError's code, read from its source."""
    tree = ast.parse(inspect.getsource(policy))
    codes: set[str] = set()
    for func in ast.walk(tree):
        if not isinstance(func, ast.FunctionDef):
            continue
        assigned = {
            target.id: node.value
            for node in ast.walk(func)
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        for call in ast.walk(func):
            if isinstance(call, ast.Call) and getattr(call.func, "id", None) == "PolicyError":
                arg = call.args[0]
                if isinstance(arg, ast.Name):
                    arg = assigned[arg.id]
                codes |= outcomes(arg)
    return codes


def test_every_policy_error_code_is_an_api_code():
    # An unknown code would turn a policy refusal into a 500 at runtime.
    codes = policy_error_codes()
    assert codes, "found no PolicyError calls; has policy.py changed shape?"
    assert codes <= {code.value for code in ErrorCode}


SPEC_FILE = Path(__file__).resolve().parents[3] / "docs" / "openapi.json"


def test_committed_spec_is_up_to_date():
    # store_client.py is written against this file, so it must match the code.
    assert SPEC_FILE.read_text(encoding="utf-8") == render(), (
        "docs/openapi.json is stale: run `just openapi` and commit it"
    )
