"""Application settings, loaded from environment variables / .env."""
from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _int(name: str, default: int) -> int:
    raw = _str(name)
    return int(raw) if raw else default


def _float(name: str, default: float | None) -> float | None:
    raw = _str(name)
    return float(raw) if raw else default


def _bool(name: str, default: bool) -> bool:
    raw = _str(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _list(name: str, default: str = "") -> tuple[str, ...]:
    raw = os.getenv(name, default)
    return tuple(item.strip() for item in raw.split(",") if item.strip())


@dataclass(frozen=True)
class Settings:
    database_url: str
    app_name: str
    long_query_seconds: int
    idle_in_tx_seconds: int
    server_memory_gb: float | None
    # safety controls
    read_only: bool
    admin_api_key: str
    min_terminate_age_seconds: int
    protected_users: tuple[str, ...]
    protected_applications: tuple[str, ...]
    protected_databases: tuple[str, ...]
    allow_superuser_termination: bool
    max_terminations_per_minute: int
    # LM Studio
    lmstudio_base_url: str
    lmstudio_model: str
    lmstudio_timeout_seconds: float

    @property
    def termination_enabled(self) -> bool:
        return not self.read_only and bool(self.admin_api_key)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=_str("DATABASE_URL", "postgresql://localhost:5432/pgdiag"),
            app_name=_str("APP_NAME", "pg-diagnostics"),
            long_query_seconds=_int("LONG_QUERY_SECONDS", 30),
            idle_in_tx_seconds=_int("IDLE_IN_TX_SECONDS", 30),
            server_memory_gb=_float("SERVER_MEMORY_GB", None),
            read_only=_bool("READ_ONLY", False),
            admin_api_key=("" if _str("ADMIN_API_KEY") == "change-me-local-dev-key"
                           else _str("ADMIN_API_KEY")),
            min_terminate_age_seconds=_int("MIN_TERMINATE_AGE_SECONDS", 10),
            protected_users=_list("PROTECTED_USERS", "postgres,rdsadmin,replicator"),
            protected_applications=_list(
                "PROTECTED_APPLICATIONS", "pgbouncer,pg_dump,pg_basebackup,walreceiver"
            ),
            protected_databases=_list("PROTECTED_DATABASES"),
            allow_superuser_termination=_bool("ALLOW_SUPERUSER_TERMINATION", False),
            max_terminations_per_minute=_int("MAX_TERMINATIONS_PER_MINUTE", 5),
            lmstudio_base_url=_str("LMSTUDIO_BASE_URL", "http://localhost:1234/v1").rstrip("/"),
            lmstudio_model=_str("LMSTUDIO_MODEL"),
            lmstudio_timeout_seconds=float(_float("LMSTUDIO_TIMEOUT_SECONDS", 180.0) or 180.0),
        )


settings = Settings.from_env()
