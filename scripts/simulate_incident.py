"""Reproduce a realistic production incident so the dashboard has something to find.

It opens several connections as the non-superuser `app_user` (SIM_DATABASE_URL):

  long-report     SELECT pg_sleep(...) — a long-running query
  checkout-bug    BEGIN; UPDATE inventory ...; then goes idle *inside* the transaction
                  (the classic "forgot to COMMIT" bug) and holds a row lock
  checkout-1/2    UPDATE the same row -> blocked by checkout-bug
  migration       LOCK TABLE inventory IN ACCESS EXCLUSIVE MODE -> queued behind checkout-bug
  dashboard-read  SELECT from inventory -> queued behind the migration (lock queue pile-up)

Root blocker = checkout-bug. Terminate it from the dashboard and watch the chain clear.

    python scripts/simulate_incident.py               # runs until Ctrl+C (default 15 min)
    python scripts/simulate_incident.py --duration 300
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import config  # noqa: E402,F401  (loads .env)

SIM_URL = os.environ["SIM_DATABASE_URL"]
stop = threading.Event()


def connect(role: str, autocommit: bool = False) -> psycopg.Connection:
    return psycopg.connect(SIM_URL, application_name=f"incident-sim:{role}", autocommit=autocommit,
                           options="-c statement_timeout=0 -c lock_timeout=0 "
                                   "-c idle_in_transaction_session_timeout=0")


def report(role: str, exc: BaseException) -> None:
    msg = str(exc).strip().splitlines()[0] if str(exc).strip() else exc.__class__.__name__
    if isinstance(exc, psycopg.errors.QueryCanceled):
        print(f"[{role}] statement cancelled (pg_cancel_backend): {msg}")
    elif isinstance(exc, (psycopg.errors.AdminShutdown, psycopg.OperationalError)):
        print(f"[{role}] session terminated (pg_terminate_backend): {msg}")
    else:
        print(f"[{role}] error: {msg}")


def long_report(duration: int) -> None:
    try:
        with connect("long-report", autocommit=True) as conn:
            print("[long-report] running a long analytical query (pg_sleep)")
            conn.execute("SELECT count(*), pg_sleep(%s) FROM products", (duration,))
            print("[long-report] finished")
    except Exception as exc:  # noqa: BLE001
        report("long-report", exc)


def idle_blocker(ready: threading.Event) -> None:
    try:
        with connect("checkout-bug") as conn:
            conn.execute("UPDATE inventory SET quantity = quantity - 1 "
                         "WHERE product_id = 1 AND warehouse = 'east'")
            print("[checkout-bug] updated a row and is now IDLE IN TRANSACTION holding its lock")
            ready.set()
            while not stop.is_set():
                time.sleep(1)
                # Probe the socket without sending a query, so the session stays idle in tx.
                if conn.closed or conn.pgconn.status != psycopg.pq.ConnStatus.OK:
                    raise psycopg.OperationalError("connection closed by server")
                try:
                    conn.pgconn.consume_input()
                except psycopg.OperationalError as exc:
                    raise psycopg.OperationalError(str(exc) or "connection closed by server")
            conn.rollback()
    except Exception as exc:  # noqa: BLE001
        report("checkout-bug", exc)
        ready.set()


def blocked_writer(role: str) -> None:
    try:
        with connect(role, autocommit=True) as conn:
            print(f"[{role}] trying to update the same row (will wait for the lock)")
            conn.execute("UPDATE inventory SET quantity = quantity + 1 "
                         "WHERE product_id = 1 AND warehouse = 'east'")
            print(f"[{role}] got the lock and finished")
    except Exception as exc:  # noqa: BLE001
        report(role, exc)


def migration() -> None:
    try:
        with connect("migration") as conn:
            print("[migration] requesting ACCESS EXCLUSIVE lock on inventory (queues behind everyone)")
            conn.execute("LOCK TABLE inventory IN ACCESS EXCLUSIVE MODE")
            print("[migration] got the lock; 'migrating' for 5s then rolling back")
            time.sleep(5)
            conn.rollback()
            print("[migration] done")
    except Exception as exc:  # noqa: BLE001
        report("migration", exc)


def dashboard_read() -> None:
    try:
        with connect("dashboard-read", autocommit=True) as conn:
            print("[dashboard-read] simple SELECT now stuck behind the queued migration")
            conn.execute("SELECT sum(quantity) FROM inventory")
            print("[dashboard-read] finished")
    except Exception as exc:  # noqa: BLE001
        report("dashboard-read", exc)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--duration", type=int, default=900, help="seconds to keep the incident alive")
    args = parser.parse_args()

    try:
        psycopg.connect(SIM_URL, connect_timeout=5).close()
    except psycopg.OperationalError as exc:
        sys.exit(f"Cannot connect as the simulator role ({SIM_URL.split('@')[-1]}): {exc}\n"
                 "Run `python scripts/init_db.py` first.")

    ready = threading.Event()
    threads = [threading.Thread(target=long_report, args=(args.duration,), daemon=True),
               threading.Thread(target=idle_blocker, args=(ready,), daemon=True)]
    for t in threads:
        t.start()
    ready.wait(10)
    time.sleep(1)
    for target, a in ((blocked_writer, ("checkout-1",)), (blocked_writer, ("checkout-2",)),
                      (migration, ()), (dashboard_read, ())):
        t = threading.Thread(target=target, args=a, daemon=True)
        t.start()
        threads.append(t)
        time.sleep(0.5)

    print(f"\nIncident running (up to {args.duration}s). Open http://127.0.0.1:8000 — "
          "Ctrl+C to stop.\n")
    deadline = time.monotonic() + args.duration
    try:
        while time.monotonic() < deadline and any(t.is_alive() for t in threads):
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nstopping…")
    stop.set()
    time.sleep(1.5)
    print("simulator exited")


if __name__ == "__main__":
    main()
