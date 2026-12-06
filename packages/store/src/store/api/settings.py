"""API settings, read from the environment: who may call the store, and its clock.

    STORE_API_KEYS='{"mcp-server": "<key>"}'   # name -> key; the name is audit_log.actor
    STORE_ADMIN_API_KEY='<key>'                # only for /v1/admin/*
    STORE_FROZEN_NOW='2026-06-01T12:00:00Z'    # pin "now" for eval runs; unset = real clock

Nothing configured means every request is refused: the store fails closed.
Keys are SecretStr, so they never show up in a repr, a log line or a traceback.
"""

from datetime import datetime
from functools import lru_cache
from typing import Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_KEY_LENGTH = 16
ADMIN_NAME = "admin"


class ApiSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="STORE_")

    api_keys: dict[str, SecretStr] = Field(
        default_factory=dict,
        description="Caller name -> key. JSON in the environment.",
    )
    admin_api_key: SecretStr | None = None
    frozen_now: datetime | None = Field(
        default=None,
        description="When set, the store's clock: every default as_of and timestamp uses it.",
    )

    @model_validator(mode="after")
    def keys_are_usable(self) -> Self:
        named = {**self.api_keys}
        if self.admin_api_key is not None:
            if ADMIN_NAME in named:
                raise ValueError(f"{ADMIN_NAME!r} is reserved for the admin key")
            named[ADMIN_NAME] = self.admin_api_key

        for name, key in named.items():
            if not name.strip():
                raise ValueError("an API key name is empty")
            if len(key.get_secret_value()) < MIN_KEY_LENGTH:
                raise ValueError(
                    f"the key for {name!r} is shorter than {MIN_KEY_LENGTH} characters"
                )

        # One key, one caller: otherwise the audit log can't say who did what.
        values = [key.get_secret_value() for key in named.values()]
        if len(set(values)) != len(values):
            raise ValueError("two callers share the same key")
        if self.frozen_now is not None and self.frozen_now.utcoffset() is None:
            raise ValueError("frozen_now needs a timezone, e.g. 2026-06-01T12:00:00Z")
        return self


@lru_cache
def get_api_settings() -> ApiSettings:
    """Read once per process. A dependency, so tests swap it with dependency_overrides."""
    return ApiSettings()
