"""Connection pool and small query helpers.

Every connection the platform opens is tagged with application_name=<APP_NAME> and has
short statement/lock timeouts, so the diagnostics tool itself can never become the
long-running query or the lock waiter it is supposed to find.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import settings

_pool: ConnectionPool | None = None


class DatabaseUnavailable(RuntimeError):
    """Raised when PostgreSQL cannot be reached."""


def _configure(conn: psycopg.Connection) -> None:
    # SET (not startup options) so pg_settings.reset_val still shows the server's real default,
    # which the configuration checks need to report on.
    conn.execute("SET statement_timeout = '10s'")
    conn.execute("SET lock_timeout = '2s'")


def init_pool() -> None:
    global _pool
    if _pool is not None:
        return
    _pool = ConnectionPool(
        conninfo=settings.database_url,
        min_size=1,
        max_size=6,
        open=False,
        kwargs={
            "application_name": settings.app_name,
            "autocommit": True,
            "row_factory": dict_row,
            "connect_timeout": 5,
        },
        configure=_configure,
    )
    # Don't block startup: the API serves health/UI even while the DB is down.
    _pool.open(wait=False)


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


@contextmanager
def get_conn() -> Iterator[psycopg.Connection]:
    if _pool is None:
        init_pool()
    assert _pool is not None
    try:
        with _pool.connection(timeout=3) as conn:
            yield conn
    except psycopg.OperationalError as exc:
        raise DatabaseUnavailable(str(exc)) from exc
    except Exception as exc:  # psycopg_pool.PoolTimeout
        if exc.__class__.__name__ == "PoolTimeout":
            raise DatabaseUnavailable(
                f"Could not get a PostgreSQL connection for {redacted_url()}: {exc}"
            ) from exc
        raise


def fetch_all(sql: str, params: dict[str, Any] | tuple | None = None) -> list[dict[str, Any]]:
    with get_conn() as conn:
        return conn.execute(sql, params).fetchall()


def fetch_one(sql: str, params: dict[str, Any] | tuple | None = None) -> dict[str, Any] | None:
    with get_conn() as conn:
        return conn.execute(sql, params).fetchone()


def redacted_url() -> str:
    """DATABASE_URL with the password hidden, for error messages."""
    try:
        info = psycopg.conninfo.conninfo_to_dict(settings.database_url)
    except Exception:
        return "<DATABASE_URL>"
    host = info.get("host", "localhost")
    port = info.get("port", "5432")
    user = info.get("user", "<os user>")
    return f"postgresql://{user}@{host}:{port}/{info.get('dbname', '')}"
