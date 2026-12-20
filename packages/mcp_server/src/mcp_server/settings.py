"""The MCP server's settings, read from `MCP_*` environment variables.

The store key is required: a server started without one stops at once with a message naming
the variable, instead of starting fine and getting a 401 on its first tool call.

The case store's URL is a settings class of its own, so Alembic can read it without a store
key. It defaults to the dev `cases` database, as the store's URL defaults to the dev `store`
one, so a host's config needs nothing new.
"""

from pydantic import Field, SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigError(Exception):
    """The settings are missing or wrong; the message names the variables to fix."""


DEV_CASES_DATABASE_URL = "postgresql+psycopg://cases_app:cases_app@localhost:5432/cases"


class CasesDatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MCP_")

    cases_database_url: str = DEV_CASES_DATABASE_URL


class Settings(CasesDatabaseSettings):
    store_url: str = "http://127.0.0.1:8000"
    store_api_key: SecretStr = Field(min_length=16)
    store_timeout_seconds: float = Field(default=10.0, gt=0)


def load_settings() -> Settings:
    """Read the settings from the environment, or raise `ConfigError` saying what to set."""
    try:
        return Settings()  # pyright: ignore[reportCallIssue]  (fields come from the environment)
    except ValidationError as e:
        # Built from loc and msg only: str(e) would include the input, which may be the key.
        problems = "; ".join(
            f"MCP_{'_'.join(str(part) for part in err['loc']).upper()}: {err['msg']}"
            for err in e.errors()
        )
        raise ConfigError(f"MCP server settings are invalid: {problems}") from None
