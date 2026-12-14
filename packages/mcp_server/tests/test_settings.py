"""The server refuses to start without a usable store key, and says which variable to set."""

import pytest

from mcp_server.settings import ConfigError, load_settings

from .conftest import TEST_KEY


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("MCP_STORE_URL", "MCP_STORE_API_KEY", "MCP_STORE_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)


def test_a_missing_key_names_the_variable() -> None:
    with pytest.raises(ConfigError, match="MCP_STORE_API_KEY: Field required"):
        load_settings()


def test_a_short_key_is_refused_without_echoing_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_STORE_API_KEY", "short-secret")

    with pytest.raises(ConfigError, match="MCP_STORE_API_KEY") as caught:
        load_settings()

    assert "short-secret" not in str(caught.value)


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_STORE_API_KEY", TEST_KEY)

    settings = load_settings()

    assert settings.store_url == "http://127.0.0.1:8000"
    assert settings.store_timeout_seconds == 10.0
    assert settings.store_api_key.get_secret_value() == TEST_KEY
    assert TEST_KEY not in repr(settings)
