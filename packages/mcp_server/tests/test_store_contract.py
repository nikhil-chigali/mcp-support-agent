"""The client against the store's published contract, `docs/openapi.json`.

The spec is read as a JSON file, never generated from `store` (the boundary rule). The store's
own drift check keeps the file in step with the store's code, so a store change that breaks
anything this client relies on fails here:

- every endpoint the client calls is a GET in the spec, its query parameters exist, and the
  spec's required query parameters are ones the client can send;
- each endpoint's 200 body is the schema its response model mirrors;
- every field a model reads exists in that schema with the same type, and the model expects
  `None` exactly when the spec allows `null`; a field the model requires is required there;
- every enum has the spec's values.
"""

import json
import types
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Union, get_args, get_origin

import pytest

from mcp_server import store_client, store_models
from mcp_server.store_client import ENDPOINTS, Endpoint
from mcp_server.store_models import StoreModel

SPEC_PATH = Path(__file__).parents[3] / "docs" / "openapi.json"
SPEC = json.loads(SPEC_PATH.read_text())
SCHEMAS: dict[str, Any] = SPEC["components"]["schemas"]

MODELS = [
    m for m in vars(store_models).values() if isinstance(m, type) and issubclass(m, StoreModel)
]
MODELS.remove(StoreModel)
ENUMS = [e for e in vars(store_models).values() if isinstance(e, type) and issubclass(e, StrEnum)]
ENUMS.remove(StrEnum)


def ref_name(node: dict[str, Any]) -> str:
    return node["$ref"].rsplit("/", 1)[-1]


def spec_type(node: dict[str, Any]) -> tuple[Any, ...]:
    """A spec property as a comparable shape: ('integer',), ('array', ...), ('nullable', ...)."""
    if "$ref" in node:
        return ("ref", ref_name(node))
    if "anyOf" in node:
        options = [o for o in node["anyOf"] if o != {"type": "null"}]
        assert len(options) == 1 and len(node["anyOf"]) == 2, f"unexpected union {node}"
        return ("nullable", spec_type(options[0]))
    if node["type"] == "array":
        return ("array", spec_type(node["items"]))
    if node["type"] == "string" and "format" in node:
        return ("string", node["format"])
    return (node["type"],)


SCALARS: dict[Any, tuple[str, ...]] = {
    int: ("integer",),
    str: ("string",),
    bool: ("boolean",),
    datetime: ("string", "date-time"),
    date: ("string", "date"),
}


def model_type(annotation: Any) -> tuple[Any, ...]:
    """A model field's annotation in the same shape as `spec_type`."""
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        options = [a for a in get_args(annotation) if a is not type(None)]
        assert len(options) == 1, f"unexpected union {annotation}"
        return ("nullable", model_type(options[0]))
    if origin is list:
        return ("array", model_type(get_args(annotation)[0]))
    if isinstance(annotation, type) and issubclass(annotation, StoreModel):
        return ("ref", annotation.spec_schema())
    if isinstance(annotation, type) and issubclass(annotation, StrEnum):
        return ("ref", annotation.__name__)
    return SCALARS[annotation]


# ---- endpoints --------------------------------------------------------------------------------


def test_every_endpoint_is_listed() -> None:
    declared = {v for v in vars(store_client).values() if isinstance(v, Endpoint)}
    assert declared == set(ENDPOINTS)


@pytest.mark.parametrize("endpoint", ENDPOINTS, ids=lambda e: e.path)
def test_endpoint_is_in_the_spec(endpoint: Endpoint[Any]) -> None:
    assert endpoint.path in SPEC["paths"], f"{endpoint.path} is gone from the spec"
    operation = SPEC["paths"][endpoint.path].get("get")
    assert operation is not None, f"GET {endpoint.path} is gone from the spec"

    params = operation.get("parameters", [])
    query = {p["name"] for p in params if p["in"] == "query"}
    required = {p["name"] for p in params if p["in"] == "query" and p.get("required")}
    assert endpoint.query <= query, f"query parameters gone: {endpoint.query - query}"
    assert required <= endpoint.query, f"the spec now requires {required - endpoint.query}"

    path_params = {p["name"] for p in params if p["in"] == "path"}
    assert path_params == {part.split("}")[0] for part in endpoint.path.split("{")[1:]}, (
        "the path's parameters changed"
    )


@pytest.mark.parametrize("endpoint", ENDPOINTS, ids=lambda e: e.path)
def test_endpoint_response_is_the_models_schema(endpoint: Endpoint[Any]) -> None:
    ok = SPEC["paths"][endpoint.path]["get"]["responses"]["200"]
    schema = ok["content"]["application/json"]["schema"]
    assert ref_name(schema) == endpoint.response.spec_schema()


def test_query_parameter_types() -> None:
    """The enums the client sends are the spec's: a renamed enum would leave them unchecked."""
    params = SPEC["paths"]["/v1/order-items/{order_item_id}/eligibility"]["get"]["parameters"]
    [reason] = [p for p in params if p["name"] == "reason"]
    assert ref_name(reason["schema"]) == store_models.Reason.__name__

    params = SPEC["paths"]["/v1/orders"]["get"]["parameters"]
    [status] = [p for p in params if p["name"] == "status"]
    assert spec_type(status["schema"]) == ("nullable", ("ref", "OrderStatus"))


# ---- models and enums -------------------------------------------------------------------------


@pytest.mark.parametrize("model", MODELS, ids=lambda m: m.__name__)
def test_model_fields_match_the_spec(model: type[StoreModel]) -> None:
    name = model.spec_schema()
    assert name in SCHEMAS, f"schema {name} is gone from the spec"
    schema = SCHEMAS[name]
    properties = schema["properties"]
    required = set(schema.get("required", []))

    for field_name, info in model.model_fields.items():
        assert field_name in properties, f"{name}.{field_name} is gone from the spec"
        assert field_name in required, f"{name}.{field_name} is no longer required"
        assert model_type(info.annotation) == spec_type(properties[field_name]), (
            f"{name}.{field_name} changed type"
        )


@pytest.mark.parametrize("enum", ENUMS, ids=lambda e: e.__name__)
def test_enum_values_match_the_spec(enum: type[StrEnum]) -> None:
    assert enum.__name__ in SCHEMAS, f"enum {enum.__name__} is gone from the spec"
    assert [e.value for e in enum] == SCHEMAS[enum.__name__]["enum"]


def test_error_envelope() -> None:
    """The client reads `code`, `message` and `details` from every error."""
    assert ref_name(SCHEMAS["ErrorEnvelope"]["properties"]["error"]) == "ErrorBody"
    body = SCHEMAS["ErrorBody"]
    assert {"code", "message"} <= set(body["required"])
    assert "details" in body["properties"]


# ---- the checks themselves --------------------------------------------------------------------


def test_the_type_check_catches_a_change() -> None:
    """Guard against a check that always passes: a changed type must not compare equal."""
    assert model_type(int | None) != spec_type({"type": "integer"})
    assert model_type(list[int]) != spec_type({"type": "array", "items": {"type": "string"}})
    assert model_type(datetime) != spec_type({"type": "string", "format": "date"})
