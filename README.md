# AI-Powered PostgreSQL Production Diagnostics Platform

**Author** — Lakshmana Kontemukkula

A dashboard and REST API for finding out why a PostgreSQL database is slow or stuck, and for
stopping the session responsible once safety checks pass. Built with FastAPI, PostgreSQL,
LM Studio and plain JavaScript.

- Finds long-running queries, sessions idle in a transaction, blocked sessions and the
  blocking chains behind them (`pg_stat_activity`, `pg_blocking_pids()`), lock contention
  (`pg_locks`), risky settings (`pg_settings`) and table bloat (`pg_stat_user_tables`).
- Cancels or terminates a session with `pg_cancel_backend()` / `pg_terminate_backend()`, but only
  after the safety checks in [Safety controls](#safety-controls) pass. Every authenticated
  attempt, including refused ones and dry runs, goes in an audit log.
- Sends a filtered snapshot of current activity to a local model in LM Studio, which explains the
  likely cause and impact and suggests what to check next. The model can't run anything.

```
pg-diagnostics/
├── app/
│   ├── main.py          FastAPI routes + serves the dashboard
│   ├── diagnostics.py   pg_stat_activity / pg_blocking_pids / pg_locks / pg_settings queries + config rules
│   ├── safety.py        termination policy (pure, unit-tested)
│   ├── actions.py       shared rate limit, audit reservation and guarded signals
│   ├── llm.py           LM Studio client (OpenAI-compatible API)
│   ├── analysis.py      telemetry selection, incident prompt and report validation
│   ├── db.py            connection pool (short statement/lock timeouts on its own connections)
│   └── config.py        settings from .env
├── static/              dashboard (index.html, app.js, styles.css), no build step
├── sql/                 schema.sql, seed.sql (demo products and inventory)
├── scripts/
│   ├── init_db.py           create DB, schema, demo data, app_user role
│   └── simulate_incident.py reproduce a real blocking incident to diagnose
├── tests/               pytest: safety policy, config rules, LLM parsing, API auth, and
│                        opt-in integration tests against a real database
└── docker-compose.yml   optional PostgreSQL 17 in Docker
```

---

## How to run

### Quick start on this Mac

Every API call needs a private `ADMIN_API_KEY` in `.env`. Enter it in **Operator** when you
open the dashboard. The UI keeps it in session storage for this tab. Use the **Authorize**
button for Swagger. An empty key or the old example value disables API access.

PostgreSQL 19 (from `/Applications/Postgres.app`) runs from a data directory inside this
project, `.pgdata/`. LM Studio has `qwen/qwen3-4b-2507` downloaded.

```bash
# PostgreSQL: start / stop / status
PGBIN=/Applications/Postgres.app/Contents/Versions/latest/bin
$PGBIN/pg_ctl -D .pgdata -l .pgdata/server.log start
# $PGBIN/pg_ctl -D .pgdata stop
$PGBIN/pg_ctl -D .pgdata status

# LM Studio: start the API server and load the model
LMS="$HOME/.lmstudio/bin/lms"
"$LMS" daemon up
"$LMS" server start --bind 127.0.0.1 --port 1234
"$LMS" load qwen/qwen3-4b-2507

# App
source .venv/bin/activate
uvicorn app.main:app --reload --port 8000     # then open http://127.0.0.1:8000
```

Don't also click *Start* in the Postgres.app window: it would try to run a second server on
port 5432. (Either use the app's own server and its data directory, or this one.)

### 1. Prerequisites

| Need | How |
|---|---|
| Python 3.11+ | already installed (`python3 --version`) |
| PostgreSQL 14+ (lock wait times use `pg_locks.waitstart`, added in 14) | [Postgres.app](https://postgresapp.com) on macOS: install, open, click *Initialize*. Or Homebrew: `brew install postgresql@17 && brew services start postgresql@17`. Or Docker: `docker compose up -d` |
| LM Studio, for incident analysis only | [lmstudio.ai](https://lmstudio.ai): install, download a chat model (Qwen3 4B Instruct, Llama 3.1 8B Instruct and Gemma 3 4B all work), then click **Start Server** on the **Developer** tab (port 1234). From the CLI: `lms server start` and `lms load <model>` |

Everything except the *Incident Analysis* tab works without LM Studio.

### 2. Install

```bash
cd pg-diagnostics
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp -n .env.example .env        # already done once; edit if your connection differs
```

Edit `.env`:
- Postgres.app / Homebrew: `DATABASE_URL=postgresql://localhost:5432/pgdiag` (default)
- Docker: `DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pgdiag`
- Generate a secret with `python -c "import secrets; print(secrets.token_urlsafe(32))"`
  and set `ADMIN_API_KEY` privately. Restart the API after changing it. Keep the service on
  loopback or behind an authenticated TLS proxy. The shared key grants administrative access.

- Generate a separate URL-safe password for the simulator and replace `YOUR_SIM_PASSWORD` in `SIM_DATABASE_URL` before running setup.

### 3. Create the database and demo data

```bash
python scripts/init_db.py
```

This creates database `pgdiag`, the tables, demo products and inventory, and a
non-superuser role `app_user` used by the incident simulator.

### 4. Start the API + dashboard

```bash
uvicorn app.main:app --reload --port 8000
```

- Dashboard: http://127.0.0.1:8000
- Interactive API docs (Swagger): http://127.0.0.1:8000/docs

### 5. Demo: diagnose and fix a live incident

In a second terminal:

```bash
source .venv/bin/activate
python scripts/simulate_incident.py
```

It opens six connections as `app_user`:

- a report query that runs for 15 minutes;
- a checkout that updates a row and then sits **idle in transaction** without committing,
  holding the row lock;
- two more checkouts waiting for that row;
- a migration waiting for an `ACCESS EXCLUSIVE` lock on the same table;
- a plain `SELECT` queued behind the migration.

The idle checkout is the root cause. Everything else is waiting on it, directly or through the
migration.

In the dashboard:
1. Enter your name and the `ADMIN_API_KEY` from `.env` in the **Operator** dialog. It opens by
   itself the first time; nothing loads until the key is set.
2. **Overview** shows blocked sessions and one root blocker (`incident-sim:checkout-bug`).
3. **Blocking & Locks** shows the chain from `pg_blocking_pids()` and the waiting locks.
4. Click **Stop…** on the root blocker. **Terminate** is already selected, because cancelling
   does nothing for a session that isn't running a statement. Enter a reason, click
   **Run safety check** (a dry run), then **Execute**. The simulator prints that the session was
   terminated, and the waiting sessions finish within a few seconds. You can also **Cancel**
   `long-report`.
5. **Audit Log** shows every attempt, including refused ones (try stopping a session within
   10 s of it starting, or a superuser session, to see the guards refuse).

### 6. Incident analysis

While the simulator is running, open **Incident Analysis** and choose **Analyze snapshot**.
Compare the reported blocker and impact against **Blocking & Locks**. Expand **Inspect the
model input** to check the evidence. Generate a fresh report after conditions change.

The model receives a timestamp, counts, sampled PIDs, states, wait types, durations, configuration
warnings and table health indicators. Raw SQL, table names, operator identities and connection
strings are excluded. Activity and lock statistics can span databases on the cluster. Keep
`LMSTUDIO_BASE_URL` local. Reports are advisory and can be wrong. There is no automatic
remediation. Databases created before the review-summary feature was removed still have their
review tables; nothing reads them, and new databases don't create them.

### 7. Tests

```bash
python -m pytest -q
# Optional local integration tests. The test role needs CREATEDB and visibility into its sessions.
PGDIAG_TEST_ADMIN_DSN='host=/tmp dbname=postgres' python -m pytest -q tests/test_incident.py
```

The integration tests create and remove a unique database per test. They signal only their own
test connections. Add `PGDIAG_LIVE_LLM=1` to send the filtered snapshot to LM Studio on
127.0.0.1:1234. Use a dedicated test cluster if other activity is sensitive.

## REST API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/health` | DB, LM Studio and safety-mode status |
| GET | `/api/overview` | KPIs: connections, long-running, idle-in-tx, blocked, cache hit ratio… |
| GET | `/api/sessions?include_idle=&include_system=` | all sessions with `blocked_by` / `blocking` and flags |
| GET | `/api/sessions/long-running?min_seconds=` | active queries over the threshold |
| GET | `/api/sessions/idle-in-transaction?min_seconds=` | open transactions doing nothing |
| GET | `/api/sessions/{pid}` | one session |
| GET | `/api/locks/blocking` | who is waiting on whom, the root blockers, and what to do about each |
| GET | `/api/locks/contention` | granted vs waiting locks per relation/mode |
| GET | `/api/config/checks` | configuration findings (critical / warning / info) |
| GET | `/api/tables/health` | dead tuples, vacuum/analyze times, scan patterns |
| POST | `/api/sessions/{pid}/terminate` | guarded cancel/terminate (`X-Admin-Key` header) |
| GET | `/api/audit` | audit log |
| GET | `/api/llm/status` | LM Studio models |
| POST | `/api/diagnostics/analyze` | fresh snapshot, model identifier and validated report |

Send `X-Admin-Key` on every API request, including dry runs. For a session action, first
retrieve `/api/sessions/{pid}`. Supply `expected_backend_start`, `expected_query_start` and
`expected_state_change` using the exact timezone-aware timestamps from that response, along
with `mode`, `reason`, `operator` and `dry_run`. Start with `dry_run: true`. Reinspect on
HTTP 409. The server rechecks timestamps in the signal statement. PostgreSQL signals target
a PID, so a tiny race remains between the final observation and delivery.

## Safety controls

| Control | Setting |
|---|---|
| Global kill switch | `READ_ONLY=true` |
| Authentication | `ADMIN_API_KEY` (required for all API routes), constant-time compare |
| Accountability | `operator` + `reason` (≥10 chars) required; authenticated, validated requests logged in `diag_audit_log` |
| Target policy | client backends only; never the platform's own connections; `PROTECTED_USERS`, `PROTECTED_APPLICATIONS`, `PROTECTED_DATABASES`; superusers refused unless `ALLOW_SUPERUSER_TERMINATION=true` |
| Minimum age | `MIN_TERMINATE_AGE_SECONDS` |
| Stale target | the session's backend, query and state timestamps must still match what the operator inspected, both in the safety check and in the statement that sends the signal |
| Blast radius | `MAX_TERMINATIONS_PER_MINUTE` across workers sharing a database |
| Least force | UI defaults to *cancel*, suggests *terminate* only for idle-in-transaction sessions |
| Self-protection | the platform's own connections use `statement_timeout=10s`, `lock_timeout=2s` |

## Permissions in a real environment

Run the platform as a dedicated role instead of a superuser:

```sql
CREATE ROLE pgdiag LOGIN PASSWORD '...';
GRANT pg_monitor TO pgdiag;          -- see all sessions, queries, settings
GRANT pg_signal_backend TO pgdiag;   -- cancel/terminate non-superuser sessions
```

Pre-create `diag_audit_log` using the audit DDL in `sql/schema.sql`. Grant the service
role SELECT, INSERT and UPDATE on that table and USAGE on its ID sequence. Real actions
require a committed audit reservation. Pending rows mean the result needs verification.
Failed writes for refusals and dry runs fall back to process memory and do not survive restarts.

## Troubleshooting

- **Every request returns 401 or 403:** 403 means `ADMIN_API_KEY` is empty or still the example
  value; set a real one and restart. 401 means the key entered in **Operator** doesn't match.
- **"PostgreSQL is unavailable":** check `DATABASE_URL`, that the server is running, and that
  `python scripts/init_db.py` ran.
- **Queries show `<insufficient privilege>`:** the connecting role lacks `pg_monitor`.
- **"LM Studio offline":** start the server in LM Studio (Developer tab) and load a model, and
  check `LMSTUDIO_BASE_URL`. For slow models, raise `LMSTUDIO_TIMEOUT_SECONDS`.
- **Simulator can't connect as app_user:** re-run `python scripts/init_db.py`. With Docker, use
  the `SIM_DATABASE_URL` from `.env.example`.
