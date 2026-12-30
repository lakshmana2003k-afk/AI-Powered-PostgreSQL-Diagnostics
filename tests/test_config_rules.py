from app.diagnostics import evaluate_config


def row(name, setting, unit=None, pending=False):
    return {"name": name, "setting": setting, "unit": unit, "pending_restart": pending}


def conf(*rows):
    return {r["name"]: r for r in rows}


def titles(findings):
    return {f["setting"]: f["severity"] for f in findings}


def test_flags_unsafe_defaults():
    c = conf(row("statement_timeout", "0", "ms"),
             row("idle_in_transaction_session_timeout", "0", "ms"),
             row("log_min_duration_statement", "-1", "ms"),
             row("autovacuum", "off"), row("fsync", "off"),
             row("max_connections", "100"), row("shared_preload_libraries", ""))
    t = titles(evaluate_config(c, {}, 10, None))
    assert t["fsync"] == "critical" and t["autovacuum"] == "critical"
    assert t["statement_timeout"] == "warning"
    assert t["idle_in_transaction_session_timeout"] == "warning"
    assert t["log_min_duration_statement"] == "warning"


def test_connection_exhaustion_is_critical():
    f = evaluate_config(conf(row("max_connections", "100"), row("shared_preload_libraries",
                        "pg_stat_statements")), {}, 90, None)
    assert any(x["title"].startswith("Connection slots") and x["severity"] == "critical" for x in f)


def test_memory_ratio_checks():
    c = conf(row("shared_buffers", "16384", "8kB"),  # 128 MB
             row("work_mem", "65536", "kB"),          # 64 MB
             row("max_connections", "500"),
             row("shared_preload_libraries", "pg_stat_statements"))
    f = evaluate_config(c, {}, 10, memory_gb=16)
    names = {x["title"] for x in f}
    assert "shared_buffers is small for this server" in names
    assert "work_mem x max_connections exceeds RAM" in names


def test_clean_config_has_no_warnings():
    c = conf(row("statement_timeout", "30000", "ms"),
             row("idle_in_transaction_session_timeout", "60000", "ms"),
             row("log_min_duration_statement", "1000", "ms"),
             row("autovacuum", "on"), row("fsync", "on"), row("max_connections", "100"),
             row("shared_preload_libraries", "pg_stat_statements"),
             row("random_page_cost", "1.1"), row("checkpoint_completion_target", "0.9"))
    f = evaluate_config(c, {"deadlocks": 0, "temp_files": 0}, 5, None)
    assert not [x for x in f if x["severity"] in ("critical", "warning")]
