"""Version and object boundaries of the local business database."""

CURRENT_VERSION = 1
MIGRATIONS = {0, CURRENT_VERSION}

# Fail closed on unknown tables or columns. The separate identity, device and
# recovery store never belongs in this business archive, even if renamed.
_COLUMNS = {
    "runs": "id mode trade_date batch_id as_of frozen",
    "signals": "id run_id mode trade_date entity_id signal_id",
    "reviews": "signal expires_at expired",
    "captures": "mode trade_date batch_id as_of digest frozen",
    "capture_clock": "id seen",
    "session_screens": "mode trade_date batch_id as_of kind captured_at frozen digest",
    "session_signals": "event signal_id version trade_date batch_id entity_id expires_at expired frozen cap cap_proof",
    "local_refresh": "trade_date batch_id digest frozen",
    "pool_batches": "run_id frozen digest",
    "pool_bars": "run_id mode entity_id trade_date as_of bar",
    "news_events": "mode signal_id event_id previous_id root_id document imported_at hold record authorization digest",
    "tracking_changes": "mode change_id signal_id recorded_at record digest",
    "watch_ticks": "mode change_id capture_mode trade_date batch_id as_of checked_at kind sample digest",
    "tracking_alerts": "mode signal_id previous_id kind change_id known_at",
    "notice_events": "id signal version kind digest known_at",
    "notice_jobs": "event target",
    "notice_topics": "event topic version trade_date run_id origin expires_at expired revision",
    "notice_steps": "event stage at record digest",
    "notice_status": "event channel state updated attempt_day proof",
    "close_reviews": "run_id frozen digest",
    "study_reports": "id mode recorded_at frozen digest",
    "shadow_events": "seq at kind candidate study run_id payload digest",
    "shadow_head": "slot digest",
    "shadow_gaps": "run_id at",
    "operation_attempts": "identity kind mode trade_date as_of attempted_at attempts",
    "operation_timings": "demo measured_at stage ms",
}


def layout(con, *, empty=False):
    version, = con.execute("PRAGMA user_version").fetchone()
    if version not in MIGRATIONS:
        raise ValueError("业务库迁移版本不受支持")
    schema = con.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
    tables = set()
    for kind, name, sql in schema:
        if kind == "index" and name == "signals_by_run" and sql == "CREATE INDEX signals_by_run ON signals(run_id)":
            continue
        if kind == "index" and sql is None and name.startswith("sqlite_autoindex_"):
            continue
        if (kind != "table" or name not in _COLUMNS or not sql.startswith("CREATE TABLE ")
                or [r[1] for r in con.execute("SELECT * FROM pragma_table_xinfo(?)", (name,))]
                != _COLUMNS[name].split()):
            raise ValueError("只允许归档已知业务表，不能包含身份、设备或其他私有表")
        tables.add(name)
    if not (empty and not schema and version == 0) and not {"runs", "signals", "reviews"} <= tables:
        raise ValueError("缺少业务库必要表")
    if version == CURRENT_VERSION and not {"operation_attempts", "operation_timings"} <= tables:
        raise ValueError("当前版本缺少批次或测量表")
    return version, schema


def migrate(con, version):
    """Called only after verifying the existing layout, inside a write transaction."""
    if version == 0:
        con.execute("""CREATE TABLE IF NOT EXISTS operation_attempts(
            identity TEXT PRIMARY KEY, kind TEXT NOT NULL, mode TEXT NOT NULL,
            trade_date TEXT NOT NULL, as_of TEXT NOT NULL, attempted_at TEXT NOT NULL, attempts INTEGER NOT NULL CHECK(attempts>0))""")
        con.execute("""CREATE TABLE IF NOT EXISTS operation_timings(
            demo INTEGER NOT NULL, measured_at TEXT NOT NULL, stage TEXT NOT NULL,
            ms REAL NOT NULL CHECK(ms>=0))""")
        con.execute("CREATE INDEX IF NOT EXISTS signals_by_run ON signals(run_id)")
        con.execute(f"PRAGMA user_version={CURRENT_VERSION}")
