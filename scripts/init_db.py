"""Create the database, schema, demo data and the non-superuser `app_user` role.

    python scripts/init_db.py            # create if missing, seed only when empty
    python scripts/init_db.py --reset    # drop demo data and reseed
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.config import settings  # noqa: E402

SIM_USER = "app_user"


def ensure_database() -> None:
    params = conninfo_to_dict(settings.database_url)
    dbname = params.get("dbname") or "pgdiag"
    admin = make_conninfo(settings.database_url, dbname="postgres")
    with psycopg.connect(admin, autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,)).fetchone()
        if not exists:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
            print(f"created database {dbname}")
        else:
            print(f"database {dbname} exists")


def ensure_sim_role(conn: psycopg.Connection) -> None:
    sim = conninfo_to_dict(os.environ["SIM_DATABASE_URL"])
    user = sim.get("user", SIM_USER)
    password = sim.get("password")
    if not password or password == "YOUR_SIM_PASSWORD":
        raise ValueError("Configure a private simulator password in SIM_DATABASE_URL.")
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (user,)).fetchone()
    stmt = "ALTER ROLE {} WITH LOGIN PASSWORD {}" if exists else "CREATE ROLE {} WITH LOGIN PASSWORD {}"
    conn.execute(sql.SQL(stmt).format(sql.Identifier(user), sql.Literal(password)))
    dbname = conn.info.dbname
    conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(dbname), sql.Identifier(user)))
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(user)))
    conn.execute(sql.SQL("GRANT SELECT ON products TO {}").format(sql.Identifier(user)))
    conn.execute(sql.SQL("GRANT SELECT, UPDATE ON inventory TO {}").format(sql.Identifier(user)))
    print(f"role {user} ready (non-superuser, used by the incident simulator)")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true", help="truncate demo tables and reseed")
    args = parser.parse_args()

    ensure_database()
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        conn.execute((ROOT / "sql" / "schema.sql").read_text())
        print("schema applied")
        if args.reset:
            conn.execute("TRUNCATE products, inventory "
                         "RESTART IDENTITY")
        if conn.execute("SELECT count(*) FROM products").fetchone()[0] == 0:
            conn.execute((ROOT / "sql" / "seed.sql").read_text())
            print("demo products and inventory seeded")
        else:
            print("demo data already present (use --reset to reseed)")
        try:
            conn.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        except psycopg.Error:
            pass  # only works when preloaded; the config checker reports it
        ensure_sim_role(conn)
    print("done")


if __name__ == "__main__":
    main()
