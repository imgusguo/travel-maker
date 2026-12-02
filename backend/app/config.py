import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict, SettingsError
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[2]


class ConfigurationError(RuntimeError):
    """Safe to print: never contains configuration values or chained exceptions."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    app_env: Literal["development", "test", "production"] = "development"
    data_mode: Literal["FIXTURE", "REAL"] = "REAL"
    planning_lock_dir: Path = ROOT / ".local" / "planning-owner"
    context_token_budget: int = Field(default=12000, ge=1, le=12000)
    model_context_window_tokens: int = Field(default=16096, ge=1)
    api_port: int = Field(default=8000, ge=1, le=65535)
    frontend_origin: str = "http://localhost:5173"
    database_url: SecretStr
    redis_url: SecretStr
    dependency_timeout_seconds: float = Field(default=2, ge=0.2, le=10)
    postgres_query_timeout: int = Field(default=2000, ge=100, le=10000)
    session_absolute_seconds: int = Field(default=604800, ge=1, le=604800)
    session_idle_seconds: int = Field(default=1800, ge=1, le=1800)
    cookie_secure: bool = False
    allowed_origins: list[str] | None = None
    cursor_signing_key: SecretStr

    @field_validator('cursor_signing_key')
    @classmethod
    def cursor_key(cls, value):
        if not re.fullmatch(r'[0-9a-fA-F]{64}', value.get_secret_value()):
            raise ValueError('Expected a separate 32-byte hexadecimal signing key')
        return value

    @property
    def browser_origins(self):
        return self.allowed_origins if self.allowed_origins is not None else [self.frontend_origin]

    @model_validator(mode="after")
    def authentication_policy(self):
        if not self.browser_origins or len(set(self.browser_origins)) != len(self.browser_origins):
            raise ValueError("Exact unique origins required")
        for origin in self.browser_origins:
            self.exact_origin(origin)
        if self.app_env == "production" and (
            not self.cookie_secure or any(not origin.startswith("https://") for origin in self.browser_origins)
        ):
            raise ValueError("Production requires secure cookies and HTTPS origins")
        return self

    @field_validator("database_url")
    @classmethod
    def postgres_dsn(cls, value: SecretStr) -> SecretStr:
        try:
            url = make_url(value.get_secret_value())
            valid = (
                url.drivername == "postgresql+psycopg"
                and url.host and url.database and url.username and url.password
                and (url.port is None or 1 <= url.port <= 65535)
                and not url.query
                and "REPLACE_WITH" not in value.get_secret_value()
            )
            if valid:
                return value
        except Exception:
            pass
        raise ValueError("invalid PostgreSQL configuration")

    @field_validator("redis_url")
    @classmethod
    def redis_dsn(cls, value: SecretStr) -> SecretStr:
        try:
            url = urlsplit(value.get_secret_value())
            valid = (
                url.scheme in {"redis", "rediss"} and url.hostname and url.password
                and (url.port is None or 1 <= url.port <= 65535)
                and url.path in {"", "/", *(f"/{i}" for i in range(16))}
                and not url.query and not url.fragment
                and "REPLACE_WITH" not in value.get_secret_value()
            )
            if valid:
                return value
        except Exception:
            pass
        raise ValueError("invalid Redis configuration")

    @field_validator("frontend_origin")
    @classmethod
    def exact_origin(cls, value: str) -> str:
        try:
            url = urlsplit(value)
            _ = url.port
            if (url.scheme in {"http", "https"} and url.hostname
                    and url.path == "" and not url.query and not url.fragment
                    and not url.username and not url.password):
                return value
        except ValueError:
            pass
        raise ValueError("expected one exact HTTP origin")


def load_settings() -> Settings:
    # Optional explicit file supports isolated validation without reading local secrets.
    env_file = os.environ.get("TM_ENV_FILE", str(ROOT / ".env"))
    try:
        return Settings(_env_file=env_file, _env_file_encoding="utf-8")
    except ValidationError as exc:
        fields = sorted({str(item["loc"][0]) if item["loc"] else "authentication_policy" for item in exc.errors()})
        raise ConfigurationError("Invalid or missing configuration fields: " + ", ".join(fields)) from None
    except SettingsError:
        raise ConfigurationError("Invalid configuration encoding") from None
