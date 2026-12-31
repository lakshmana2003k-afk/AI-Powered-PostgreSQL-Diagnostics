/* PG Diagnostics dashboard — vanilla JS, no build step. */
"use strict";

const $ = (sel) => document.querySelector(sel);
const state = {
  tab: "overview",
  health: null,
  sessions: [],

  killTarget: null,
  dryRunOk: false,
};

// ------------------------------------------------------------------ utils
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => (
  { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function dur(sec) {
  if (sec == null) return "–";
  sec = Math.max(0, sec);
  if (sec < 60) return `${sec.toFixed(1)}s`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m ${Math.floor(sec % 60)}s`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h ${Math.floor((sec % 3600) / 60)}m`;
  return `${Math.floor(sec / 86400)}d ${Math.floor((sec % 86400) / 3600)}h`;
}
function bytes(n) {
  if (n == null) return "–";
  const u = ["B", "kB", "MB", "GB", "TB"]; let i = 0;
  while (Math.abs(n) >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i ? 1 : 0)} ${u[i]}`;
}
const ts = (v) => (v ? new Date(v).toLocaleString() : "–");

async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: { "X-Admin-Key": operator().key, "Content-Type": "application/json", ...(opts.headers || {}) },
  });
  let body = null;
  try { body = await res.json(); } catch { /* empty */ }
  if (!res.ok && res.status !== 409) {
    const detail = body?.detail;
    const msg = typeof detail === "string" ? detail : JSON.stringify(detail ?? body ?? res.statusText);
    throw Object.assign(new Error(msg), { status: res.status });
  }
  return { status: res.status, body };
}

function banner(msg, kind = "error") {
  const el = $("#banner");
  if (!msg) { el.classList.add("hidden"); return; }
  el.className = `banner ${kind}`;
  el.textContent = msg;
}

function table(cols, rows, empty = "Nothing to show.") {
  if (!rows.length) return `<p class="empty">${esc(empty)}</p>`;
  const head = cols.map((c) => `<th class="${c.cls || ""}">${esc(c.label)}</th>`).join("");
  const body = rows.map((r) => `<tr class="${r._rowcls || ""}">${cols.map((c) =>
    `<td class="${c.cls || ""}">${c.render ? c.render(r) : esc(r[c.key])}</td>`).join("")}</tr>`).join("");
  return `<div class="table-wrap"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}

const stateBadge = (s) => {
  const cls = !s ? "muted" : s === "active" ? "ok" : s.startsWith("idle in transaction") ? "bad" : "muted";
  return `<span class="badge ${cls}">${esc(s || "–")}</span>`;
};
const flagBadges = (flags = []) => flags.map((f) => {
  const label = { long_running: "long-running", idle_in_transaction: "idle in tx", blocked: "blocked", blocker: "blocker" }[f] || f;
  const cls = f === "blocker" || f === "idle_in_transaction" ? "bad" : "warn";
  return `<span class="badge ${cls}">${label}</span>`;
}).join(" ");
const queryCell = (q) => `<code class="q" title="${esc(q)}">${esc(q || "")}</code>`;
const pidList = (arr) => (arr && arr.length ? arr.map((p) => `<span class="pid">${p}</span>`).join(" ") : "–");

// ------------------------------------------------------------------ health
async function loadHealth() {
  try {
    const { body } = await api("/api/health");
    state.health = body;
    const db = body.database;
    $("#pill-db").className = `pill ${db.ok ? "ok" : "bad"}`;
    $("#pill-db").textContent = db.ok ? `PostgreSQL ${db.version}` : "PostgreSQL down";
    $("#pill-db").title = db.ok ? "" : db.error;
    const llm = body.llm;
    $("#pill-llm").className = `pill ${llm.available ? "ok" : "warn"}`;
    $("#pill-llm").textContent = llm.available ? `LM Studio: ${llm.model || "no model"}` : "LM Studio offline";
    $("#pill-llm").title = llm.available ? llm.base_url : llm.error;
    const s = body.safety;
    $("#pill-safety").className = `pill ${s.termination_enabled ? "warn" : "ok"}`;
    $("#pill-safety").textContent = s.read_only ? "Read-only" : s.termination_enabled ? "Kill enabled (guarded)" : "Kill disabled";
    if (!db.ok) banner(`Cannot reach PostgreSQL: ${db.error}`);
    else banner(null);
  } catch (e) {
    state.health = null;
    banner(e.message);
  }
}

// ------------------------------------------------------------------ overview
async function loadOverview() {
  const [{ body: o }, { body: blk }, { body: longq }, { body: idle }] = await Promise.all([
    api("/api/overview"), api("/api/locks/blocking"),
    api("/api/sessions/long-running"), api("/api/sessions/idle-in-transaction"),
  ]);
  const srv = o.server, st = o.stats, c = o.counts;
  const util = o.connection_utilization_pct;
  const kpi = (label, value, cls = "", hint = "") =>
    `<div class="kpi ${cls}"><div class="kpi-value">${value}</div><div class="kpi-label">${esc(label)}</div>${hint ? `<div class="kpi-hint">${esc(hint)}</div>` : ""}</div>`;
  $("#kpis").innerHTML = [
    kpi("Connections", `${srv.client_connections}/${srv.max_connections}`, util >= 80 ? "bad" : util >= 60 ? "warn" : "", `${util}% used`),
    kpi("Long-running queries", c.long_running, c.long_running ? "warn" : "", `≥ ${o.thresholds.long_query_seconds}s`),
    kpi("Idle in transaction", c.idle_in_transaction, c.idle_in_transaction ? "bad" : "", `≥ ${o.thresholds.idle_in_tx_seconds}s`),
    kpi("Blocked sessions", c.blocked, c.blocked ? "bad" : ""),
    kpi("Root blockers", c.root_blockers, c.root_blockers ? "bad" : ""),
    kpi("Cache hit ratio", st.cache_hit_ratio != null ? `${st.cache_hit_ratio}%` : "–", st.cache_hit_ratio != null && st.cache_hit_ratio < 95 ? "warn" : ""),
    kpi("Deadlocks", st.deadlocks ?? "–", st.deadlocks ? "warn" : "", "since stats reset"),
    kpi("Database size", bytes(srv.db_size_bytes)),
  ].join("");

  const total = o.connection_states.reduce((a, s) => a + s.count, 0) || 1;
  $("#conn-states").innerHTML = o.connection_states.map((s) => `
    <div class="bar-row"><span class="bar-label">${esc(s.state)}</span>
      <span class="bar"><span class="bar-fill ${s.state.startsWith("idle in") ? "bad" : s.state === "active" ? "ok" : ""}" style="width:${(100 * s.count / total).toFixed(1)}%"></span></span>
      <span class="bar-num">${s.count}</span></div>`).join("") || `<p class="empty">No client connections.</p>`;

  $("#server-info").innerHTML = `<div class="kv">
    <div><span>Version</span><b>${esc(srv.version)}</b></div>
    <div><span>Database</span><b>${esc(srv.database)}</b></div>
    <div><span>Connected as</span><b>${esc(srv.connected_as)}${srv.is_superuser ? " (superuser)" : ""}</b></div>
    <div><span>pg_monitor</span><b>${srv.has_pg_monitor ? "yes" : "no — other users' queries may be hidden"}</b></div>
    <div><span>Uptime</span><b>${dur(srv.uptime_seconds)}</b></div>
    <div><span>Role</span><b>${srv.in_recovery ? "replica (in recovery)" : "primary"}</b></div>
    <div><span>Commits / rollbacks</span><b>${st.xact_commit ?? "–"} / ${st.xact_rollback ?? "–"}</b></div>
    <div><span>Temp files</span><b>${st.temp_files ?? "–"} (${bytes(st.temp_bytes)})</b></div></div>`;

  const items = [];
  blk.root_blockers.forEach((r) => items.push(`<div class="attn bad">
    <div><b>Root blocker pid <span class="pid">${r.pid}</span></b> (${esc(r.username)}, ${esc(r.application_name || "no app")}) is blocking <b>${r.total_blocked}</b> session(s) — ${stateBadge(r.state)}
    <div class="muted small">${esc(r.recommendation)}</div>${queryCell(r.query)}</div>
    <button class="btn danger sm" data-kill="${r.pid}">Stop…</button></div>`));
  idle.forEach((s) => { if (!blk.root_blockers.some((r) => r.pid === s.pid)) items.push(`<div class="attn bad">
    <div><b>pid <span class="pid">${s.pid}</span> idle in transaction</b> for ${dur(s.state_seconds)} (${esc(s.username)}, ${esc(s.application_name || "no app")})${queryCell(s.query)}</div>
    <button class="btn danger sm" data-kill="${s.pid}">Stop…</button></div>`); });
  longq.forEach((s) => items.push(`<div class="attn warn">
    <div><b>pid <span class="pid">${s.pid}</span> running for ${dur(s.query_seconds)}</b> (${esc(s.username)}, ${esc(s.application_name || "no app")}) ${s.wait_event ? `waiting on ${esc(s.wait_event_type)}:${esc(s.wait_event)}` : ""}${queryCell(s.query)}</div>
    <button class="btn danger sm" data-kill="${s.pid}">Stop…</button></div>`));
  $("#attention").innerHTML = items.join("") || `<p class="empty ok-text">✓ No long-running queries, idle transactions or blocking right now.</p>`;
}

// ------------------------------------------------------------------ sessions
async function loadSessions() {
  const { body } = await api(`/api/sessions?include_idle=${$("#show-idle").checked}`);
  state.sessions = body;
  renderSessions();
}
function renderSessions() {
  const f = $("#session-filter").value.toLowerCase();
  const onlyFlagged = $("#only-flagged").checked;
  const rows = state.sessions.filter((s) =>
    (!onlyFlagged || s.flags.length) &&
    (!f || `${s.pid} ${s.username} ${s.application_name} ${s.database} ${s.query}`.toLowerCase().includes(f)))
    .map((s) => ({ ...s, _rowcls: s.flags.includes("blocker") ? "row-bad" : s.flags.length ? "row-warn" : "" }));
  $("#sessions-table").innerHTML = table([
    { label: "PID", render: (s) => `<span class="pid">${s.pid}</span>` },
    { label: "User", key: "username" },
    { label: "Application", key: "application_name" },
    { label: "State", render: (s) => stateBadge(s.state) },
    { label: "Duration", cls: "num", render: (s) => dur(s.activity_seconds) },
    { label: "Tx age", cls: "num", render: (s) => dur(s.xact_seconds) },
    { label: "Wait", render: (s) => (s.wait_event ? `${esc(s.wait_event_type)}: ${esc(s.wait_event)}` : "–") },
    { label: "Blocked by", render: (s) => pidList(s.blocked_by) },
    { label: "Blocking", render: (s) => pidList(s.blocking) },
    { label: "Flags", render: (s) => flagBadges(s.flags) },
    { label: "Query", cls: "qcol", render: (s) => queryCell(s.query) },
    { label: "", render: (s) => `<button class="btn danger sm" data-kill="${s.pid}">Stop…</button>` },
  ], rows, "No sessions match.");
}

// ------------------------------------------------------------------ locks
async function loadLocks() {
  const [{ body: blk }, { body: locks }] = await Promise.all([api("/api/locks/blocking"), api("/api/locks/contention")]);
  $("#root-blockers").innerHTML = blk.root_blockers.length ? blk.root_blockers.map((r) => `
    <div class="attn bad"><div>
      <b>pid <span class="pid">${r.pid}</span></b> · ${esc(r.username)} · ${esc(r.application_name || "no app")} · ${stateBadge(r.state)} · transaction open ${dur(r.xact_seconds)}
      <div>Directly blocking ${pidList(r.directly_blocking)} — <b>${r.total_blocked}</b> session(s) affected in total</div>
      <div class="muted small">${esc(r.recommendation)}</div>${queryCell(r.query)}</div>
      <button class="btn danger sm" data-kill="${r.pid}">Stop…</button></div>`).join("")
    : `<p class="empty ok-text">✓ No blocking chains.</p>`;
  $("#blocking-edges").innerHTML = table([
    { label: "Blocked PID", render: (e) => `<span class="pid">${e.blocked_pid}</span>` },
    { label: "User", key: "blocked_user" },
    { label: "Waiting", cls: "num", render: (e) => dur(e.blocked_seconds) },
    { label: "Wants lock", render: (e) => `${esc(e.waiting_mode || "")} ${e.waiting_relation ? `on <b>${esc(e.waiting_relation)}</b>` : `(${esc(e.waiting_locktype || "")})`}` },
    { label: "Blocked query", cls: "qcol", render: (e) => queryCell(e.blocked_query) },
    { label: "Blocking PID", render: (e) => `<span class="pid">${e.blocking_pid}</span>` },
    { label: "Blocker state", render: (e) => stateBadge(e.blocking_state) },
    { label: "Blocker query", cls: "qcol", render: (e) => queryCell(e.blocking_query) },
  ], blk.edges, "No sessions are waiting on locks.");
  $("#lock-contention").innerHTML = table([
    { label: "Target", render: (l) => `<b>${esc(l.target)}</b>` },
    { label: "Lock type", key: "locktype" },
    { label: "Mode", key: "mode" },
    { label: "Granted", cls: "num", key: "granted" },
    { label: "Waiting", cls: "num", render: (l) => (l.waiting ? `<span class="badge bad">${l.waiting}</span>` : "0") },
    { label: "Waiting PIDs", render: (l) => pidList(l.waiting_pids) },
  ], locks, "No locks held by other sessions.");
}

// ------------------------------------------------------------------ config
async function loadConfig() {
  const { body } = await api("/api/config/checks");
  $("#config-findings").innerHTML = body.findings.length ? body.findings.map((f) => `
    <div class="finding ${f.severity}">
      <span class="badge ${f.severity === "critical" ? "bad" : f.severity === "warning" ? "warn" : "info"}">${f.severity}</span>
      <div><b>${esc(f.title)}</b> <code>${esc(f.setting)}${f.current ? ` = ${esc(f.current)}` : ""}</code>
        <div class="muted small">${esc(f.detail)}</div>
        <div class="small">→ ${esc(f.recommendation)}</div></div></div>`).join("")
    : `<p class="empty ok-text">✓ No configuration issues found.</p>`;
  if (!body.server_memory_gb) $("#config-findings").insertAdjacentHTML("beforeend",
    `<p class="muted small">Tip: set SERVER_MEMORY_GB in .env to enable memory-ratio checks.</p>`);
  $("#config-settings").innerHTML = table([
    { label: "Setting", render: (s) => `<code>${esc(s.name)}</code>` },
    { label: "Value", render: (s) => `<b>${esc(s.display)}</b>` },
    { label: "Source", key: "source" },
    { label: "Change needs", key: "context" },
    { label: "Description", cls: "muted", key: "short_desc" },
  ], body.settings);
}

// ------------------------------------------------------------------ tables
async function loadTables() {
  const { body } = await api("/api/tables/health");
  $("#table-health").innerHTML = table([
    { label: "Table", render: (t) => `<b>${esc(t.schemaname)}.${esc(t.relname)}</b>` },
    { label: "Size", cls: "num", key: "total_size" },
    { label: "Live rows", cls: "num", key: "n_live_tup" },
    { label: "Dead rows", cls: "num", key: "n_dead_tup" },
    { label: "Dead %", cls: "num", render: (t) => (t.dead_pct ?? 0) + "%" },
    { label: "Seq / idx scans", cls: "num", render: (t) => `${t.seq_scan ?? 0} / ${t.idx_scan ?? 0}` },
    { label: "Last autovacuum", render: (t) => ts(t.last_autovacuum || t.last_vacuum) },
    { label: "Last analyze", render: (t) => ts(t.last_autoanalyze || t.last_analyze) },
    { label: "Notes", render: (t) => t.notes.map((n) => `<span class="badge warn">${esc(n)}</span>`).join(" ") || "–" },
  ], body, "No user tables.");
}

// ------------------------------------------------------------------ audit
async function loadAudit() {
  const { body } = await api("/api/audit");
  $("#audit-table").innerHTML = table([
    { label: "When", render: (a) => ts(a.at) },
    { label: "Operator", key: "operator" },
    { label: "Action", render: (a) => `${esc(a.action)}${a.dry_run ? ' <span class="badge info">dry run</span>' : ""}` },
    { label: "PID", render: (a) => `<span class="pid">${a.target_pid}</span>` },
    { label: "Target", render: (a) => `${esc(a.target_user || "–")} · ${esc(a.target_app || "–")}` },
    { label: "Reason", key: "reason" },
    { label: "Outcome", render: (a) => `<span class="badge ${a.outcome === "refused" ? "bad" : a.dry_run ? "info" : "ok"}">${esc(a.outcome)}</span>` },
    { label: "Violations", cls: "small", render: (a) => (a.violations || []).map(esc).join("<br>") || "–" },
  ], body, "No actions recorded yet.");
}

async function analyzeIncident() {
  const button = $("#analyze"), panel = $("#incident");
  button.disabled = true;
  panel.innerHTML = '<div class="card loading"><span class="spinner"></span>Analyzing current database activity…</div>';
  try {
    const { body } = await api("/api/diagnostics/analyze", { method: "POST" });
    const { report: r, snapshot: s } = body;
    const items = (list) => list.map(item => `<li>${esc(item)}</li>`).join("");
    const style = { normal: "ok", warning: "warn", critical: "bad" }[r.severity];
    panel.innerHTML = `
      <div class="card">
        <h3><span class="badge ${style}">${esc(r.severity)}</span> ${esc(r.summary)}</h3>
        <p class="muted">Captured ${ts(s.captured_at)} · ${esc(body.model)} · ${s.blocked} blocked · ${s.long_running} long-running</p>
        <h4>Likely cause</h4><p>${esc(r.likely_cause)}</p>
        <h4>Impact</h4><p>${esc(r.impact)}</p>
      </div>
      <div class="grid2">
        <div class="card"><h3>Evidence</h3><ul>${items(r.evidence)}</ul></div>
        <div class="card"><h3>Next checks</h3><ol>${items(r.next_checks)}</ol></div>
      </div>
      <details class="card"><summary>Inspect the model input</summary><pre>${esc(JSON.stringify(s, null, 2))}</pre></details>`;
  } catch (e) {
    panel.innerHTML = `<div class="banner error">${esc(e.message)}</div>`;
  } finally {
    button.disabled = false;
  }
}

// ------------------------------------------------------------------ kill dialog
const operator = () => ({ name: sessionStorage.getItem("op-name") || "", key: sessionStorage.getItem("op-key") || "" });

async function openKill(pid) {
  let s = state.sessions.find((x) => x.pid === pid);
  try { s = (await api(`/api/sessions/${pid}`)).body; } catch (e) { banner(e.message); return; }
  state.killTarget = s;
  state.dryRunOk = false;
  $("#kill-exec").disabled = true;
  $("#kill-title").textContent = `Stop session ${pid}`;
  $("#kill-session").innerHTML = `
    <div><span>User / DB</span><b>${esc(s.username)} / ${esc(s.database)}</b></div>
    <div><span>Application</span><b>${esc(s.application_name || "–")}</b></div>
    <div><span>State</span><b>${stateBadge(s.state)} for ${dur(s.activity_seconds)}</b></div>
    <div><span>Blocking</span><b>${pidList(s.blocking)}</b></div>
    <div class="wide"><span>Query</span>${queryCell(s.query)}</div>`;
  const idleTx = (s.state || "").startsWith("idle in transaction");
  document.querySelector(`input[name=mode][value=${idleTx ? "terminate" : "cancel"}]`).checked = true;
  $("#kill-checks").innerHTML = operator().name ? "" :
    `<div class="banner warn">Set your operator name and admin key first (Operator button) — required to execute.</div>`;
  $("#kill-dialog").showModal();
}

function killBody(dryRun) {
  return JSON.stringify({
    mode: document.querySelector("input[name=mode]:checked").value,
    reason: $("#kill-reason").value.trim(),
    operator: operator().name,
    expected_query_start: state.killTarget.query_start,
    expected_state_change: state.killTarget.state_change,
    expected_backend_start: state.killTarget.backend_start,
    dry_run: dryRun,
  });
}

async function killRequest(dryRun) {
  if ($("#kill-reason").value.trim().length < 10) {
    $("#kill-checks").innerHTML = `<div class="banner warn">Enter a reason of at least 10 characters (it goes in the audit log).</div>`;
    return;
  }
  if (operator().name.length < 2) {
    $("#kill-checks").textContent = "Set your operator name before running a check.";
    return;
  }
  const requestBody = killBody(dryRun);
  state.dryRunOk = false;
  $("#kill-exec").disabled = true;
  const out = $("#kill-checks");
  out.innerHTML = `<div class="loading"><span class="spinner"></span> ${dryRun ? "Checking safety rules…" : "Sending signal…"}</div>`;
  try {
    const { body } = await api(`/api/sessions/${state.killTarget.pid}/terminate`, {
      method: "POST", body: requestBody,
    });
    if (requestBody !== killBody(dryRun)) return;
    const v = body.violations.map((x) => `<li class="bad-text">✗ ${esc(x)}</li>`).join("");
    const w = body.warnings.map((x) => `<li class="warn-text">! ${esc(x)}</li>`).join("");
    out.innerHTML = `<div class="banner ${body.allowed ? (dryRun ? "ok" : "ok") : "error"}">
      <b>${body.allowed ? (dryRun ? "Safety check passed" : "Done") : "Refused"}</b> — ${esc(body.outcome)}
      <ul class="checks">${v}${w}</ul></div>`;
    state.dryRunOk = dryRun && body.allowed;
    $("#kill-exec").disabled = !state.dryRunOk;
    if (!dryRun) { $("#kill-exec").disabled = true; refresh(); }
  } catch (e) {
    out.innerHTML = `<div class="banner error">${esc(e.message)}</div>`;
  }
}

// ------------------------------------------------------------------ wiring
const loaders = {
  overview: loadOverview, sessions: loadSessions, locks: loadLocks, config: loadConfig,
  tables: loadTables, analysis: () => {}, audit: loadAudit,
};

async function refresh() {
  await loadHealth();
  if (!state.health?.database.ok) return;
  try { await loaders[state.tab](); } catch (e) { banner(e.message); }
}

function switchTab(tab) {
  state.tab = tab;
  document.querySelectorAll("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  document.querySelectorAll(".tab").forEach((s) => s.classList.toggle("active", s.id === `tab-${tab}`));
  refresh();
}

document.addEventListener("click", (ev) => {
  const kill = ev.target.closest("[data-kill]");
  if (kill) { openKill(+kill.dataset.kill); return; }

  const q = ev.target.closest("code.q");
  if (q) q.classList.toggle("open");
});
$("#tabs").addEventListener("click", (ev) => { const b = ev.target.closest("button"); if (b) switchTab(b.dataset.tab); });
$("#btn-refresh").onclick = refresh;
$("#show-idle").onchange = loadSessions;
$("#only-flagged").onchange = renderSessions;
$("#session-filter").oninput = renderSessions;
$("#analyze").onclick = analyzeIncident;
$("#kill-cancel").onclick = () => $("#kill-dialog").close();
$("#kill-dryrun").onclick = () => killRequest(true);
$("#kill-exec").onclick = () => { if (state.dryRunOk) killRequest(false); };
document.querySelectorAll("input[name=mode]").forEach((r) => r.onchange = () => { state.dryRunOk = false; $("#kill-exec").disabled = true; });
$("#kill-reason").oninput = () => { state.dryRunOk = false; $("#kill-exec").disabled = true; };
$("#btn-operator").onclick = () => {
  $("#op-name").value = operator().name; $("#op-key").value = operator().key; $("#op-dialog").showModal();
};
$("#op-save").onclick = () => {
  sessionStorage.setItem("op-name", $("#op-name").value.trim());
  sessionStorage.setItem("op-key", $("#op-key").value.trim());
  location.reload();
};

setInterval(() => {
  const modalOpen = $("#kill-dialog").open || $("#op-dialog").open;
  if ($("#auto-refresh").checked && !modalOpen && !["analysis", "config"].includes(state.tab)) refresh();
}, 5000);

if (operator().key) refresh();
else $("#btn-operator").click();
