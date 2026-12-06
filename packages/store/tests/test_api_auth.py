"""API keys: who gets in, what they are called, and the error when they don't.

The real routes are still stubs, so these tests mount small probe routes that use
the same dependencies the real ones do.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import func, select

from store.api.deps import AdminKeyName, ApiKeyName, DbSession
from store.api.settings import ApiSettings, get_api_settings
from store.models import Customer

from .conftest import ADMIN_AUTH, AUTH


@pytest.fixture
def app(app: FastAPI) -> FastAPI:
    @app.get("/v1/_probe")
    def probe(caller: ApiKeyName) -> dict[str, str]:
        return {"caller": caller}

    @app.get("/v1/admin/_probe")
    def admin_probe(caller: AdminKeyName) -> dict[str, str]:
        return {"caller": caller}

    @app.get("/v1/_probe/customers")
    def count_customers(caller: ApiKeyName, session: DbSession) -> dict[str, int]:
        return {"customers": session.scalar(select(func.count()).select_from(Customer)) or 0}

    return app


def error_code(response) -> str:
    return response.json()["error"]["code"]


# --- Normal keys ----------------------------------------------------------------


def test_a_known_key_gets_in_under_its_name(client: TestClient):
    response = client.get("/v1/_probe", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {"caller": "mcp-server"}


def test_no_key_is_401_in_the_envelope(client: TestClient):
    response = client.get("/v1/_probe")
    assert response.status_code == 401
    assert response.json() == {
        "error": {"code": "unauthorized", "message": "Missing X-API-Key header.", "details": {}}
    }


def test_an_unknown_key_is_401(client: TestClient):
    response = client.get("/v1/_probe", headers={"X-API-Key": "not-a-real-key-at-all"})
    assert response.status_code == 401
    assert error_code(response) == "unauthorized"


def test_the_admin_key_is_not_a_normal_key(client: TestClient):
    assert client.get("/v1/_probe", headers=ADMIN_AUTH).status_code == 401


# --- Admin key ------------------------------------------------------------------


def test_the_admin_key_opens_admin_routes(client: TestClient):
    response = client.get("/v1/admin/_probe", headers=ADMIN_AUTH)
    assert response.json() == {"caller": "admin"}


def test_a_normal_key_is_refused_on_admin_routes(client: TestClient):
    response = client.get("/v1/admin/_probe", headers=AUTH)
    assert response.status_code == 401
    assert response.json()["error"]["message"] == "This endpoint needs the admin key."


def test_no_admin_key_configured_means_no_admin_access(app: FastAPI, client: TestClient):
    no_admin = ApiSettings(api_keys={"mcp-server": SecretStr("test-mcp-server-key")})
    app.dependency_overrides[get_api_settings] = lambda: no_admin
    assert client.get("/v1/admin/_probe", headers=ADMIN_AUTH).status_code == 401


# --- Settings -------------------------------------------------------------------


def test_nothing_configured_refuses_everyone(app: FastAPI, client: TestClient, monkeypatch):
    monkeypatch.delenv("STORE_API_KEYS", raising=False)
    monkeypatch.delenv("STORE_ADMIN_API_KEY", raising=False)
    app.dependency_overrides[get_api_settings] = lambda: ApiSettings()
    assert client.get("/v1/_probe", headers=AUTH).status_code == 401


def test_keys_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("STORE_API_KEYS", '{"mcp-server": "env-mcp-server-key"}')
    monkeypatch.setenv("STORE_ADMIN_API_KEY", "env-admin-key-00000")
    settings = ApiSettings()
    assert settings.api_keys["mcp-server"].get_secret_value() == "env-mcp-server-key"
    assert "env-mcp-server-key" not in repr(settings)  # SecretStr hides it


@pytest.mark.parametrize(
    ("keys", "admin", "problem"),
    [
        ({"mcp-server": "short"}, None, "shorter than 16"),
        ({"": "a-long-enough-key-1"}, None, "name is empty"),
        ({"a": "the-same-key-twice", "b": "the-same-key-twice"}, None, "share the same key"),
        ({"mcp-server": "the-same-key-twice"}, "the-same-key-twice", "share the same key"),
        ({"admin": "a-long-enough-key-1"}, "a-long-enough-key-2", "reserved"),
    ],
)
def test_unusable_keys_stop_the_store_starting(keys, admin, problem):
    with pytest.raises(ValidationError, match=problem):
        ApiSettings(api_keys=keys, admin_api_key=admin)


# --- Database fixture -----------------------------------------------------------


def test_requests_see_the_seeded_database(client: TestClient, db):
    response = client.get("/v1/_probe/customers", headers=AUTH)
    assert response.json() == {"customers": 40}


def test_writes_in_one_test_are_rolled_back(db):
    db.add(Customer(name="Temp Customer", email="temp@example.com"))
    db.commit()  # a savepoint release; the test's outer transaction still rolls back
    assert db.scalar(select(func.count()).select_from(Customer)) == 41


def test_the_next_test_starts_from_the_clean_seed(db):
    assert db.scalar(select(func.count()).select_from(Customer)) == 40
