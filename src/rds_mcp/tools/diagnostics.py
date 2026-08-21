"""The investigations this server exists for.

Every tool here consults the capability probe first and explains what is missing
rather than surfacing a raw SQL error, because the diagnostic views differ
between MariaDB and MySQL and are frequently disabled or ungranted.
"""

from __future__ import annotations

from typing import Any

import pymysql

from rds_mcp.connection import run
from rds_mcp.engines.base import CapabilityError
from rds_mcp.formatting import render
from rds_mcp.runtime import Runtime, Session

_SYSTEM_SCHEMAS = ("information_schema", "performance_schema", "mysql", "sys")


def active_queries(
    rt: Runtime,
    min_seconds: int = 0,
    include_sleeping: bool = False,
    profile: str | None = None,
) -> str:
    session = rt.session(profile)
    sql = session.engine.processlist_sql(session.caps, include_sleeping)
    rows, _ = run(session.conn, sql, (min_seconds,))

    parts = [
        f"**profile:** `{session.profile.name}`  "
        f"**threads:** {len(rows):,} (running ≥ {min_seconds}s)"
    ]
    if not session.caps.has_process_grant:
        parts.append(
            "_Only this user's own connections are visible: the PROCESS privilege is "
            "not granted._"
        )
    if not rows:
        parts.append(
            "_Nothing is running that long. If a client reported a timeout, it may "
            "have already given up — check `slow_queries` for what ran recently._"
        )
    return "\n\n".join(parts) + "\n\n" + render(rows)


def blocking_locks(rt: Runtime, profile: str | None = None) -> str:
    session = rt.session(profile)

    if session.caps.lock_waits_source is None:
        return _no_lock_view_fallback(session)

    rows, _ = run(session.conn, session.engine.lock_waits_sql(session.caps))
    header = (
        f"**profile:** `{session.profile.name}`  "
        f"**source:** `{session.caps.lock_waits_source}`"
    )
    if not rows:
        return (
            header
            + "\n\n**No transaction is waiting on a lock.** If a statement is slow, "
            "the cause is the work it is doing, not contention — check `explain_query` "
            "and `index_check`."
        )
    return "\n\n".join([header, _root_blockers(rows), render(rows)])


def _root_blockers(rows: list[dict[str, Any]]) -> str:
    """Name the transaction at the head of the chain.

    The lock-wait views report every blocker/waiter pair, so one stuck
    transaction with a queue behind it produces a table that grows quadratically
    and buries the only thread worth acting on. A root blocker is one that blocks
    someone while waiting on no one.
    """
    waiting = {r.get("waiting_thread") for r in rows}
    roots: dict[Any, dict[str, Any]] = {}
    for row in rows:
        thread = row.get("blocking_thread")
        if thread is None or thread in waiting or thread in roots:
            continue
        roots[thread] = row

    if not roots:
        # Every blocker is itself blocked: either a deadlock the server has not
        # yet resolved, or the chain head committed between the two reads.
        return (
            "_Every blocking transaction is itself waiting. That is a cycle or a "
            "chain whose head has just finished — re-run to confirm before acting._"
        )

    blocked = len({r.get("waiting_thread") for r in rows} - {None})
    lines = [
        f"**Root blocker{'s' if len(roots) > 1 else ''}: "
        f"{blocked} transaction{'s' if blocked != 1 else ''} waiting.** "
        "These threads block others and wait on nothing, so they are the head of "
        "the chain:"
    ]
    for thread, row in roots.items():
        statement = (row.get("blocking_statement") or "").strip() or "(idle in transaction)"
        if len(statement) > 120:
            statement = statement[:117] + "…"
        lines.append(
            f"- thread `{thread}` (trx `{row.get('blocking_trx')}`, "
            f"state `{row.get('blocking_state')}`): `{statement}`"
        )
    lines.append(
        "Use `suggest_statement(\"kill_query\", ...)` for the statement to end one — "
        "this server will not run it."
    )
    return "\n".join(lines)


def _no_lock_view_fallback(session: Session) -> str:
    """MariaDB 10.6+ dropped INNODB_LOCK_WAITS; infer waits from the process list."""
    rows, _ = run(
        session.conn,
        """
        SELECT ID AS thread_id, USER AS user, DB AS db, TIME AS seconds,
               STATE AS state, INFO AS statement
        FROM information_schema.PROCESSLIST
        WHERE STATE LIKE '%lock%' OR STATE LIKE '%wait%'
        ORDER BY TIME DESC
        """,
    )
    note = (
        f"_This server ({session.caps.version}) exposes no lock-wait view, so the "
        "blocker cannot be identified directly. Threads whose state mentions a lock "
        "or wait are shown instead._"
    )
    if not rows:
        return note + "\n\n**No thread appears to be waiting on a lock.**"
    return note + "\n\n" + render(rows)


def slow_queries(
    rt: Runtime, top: int = 20, source: str = "auto", profile: str | None = None
) -> str:
    session = rt.session(profile)
    caps = session.caps

    chosen = source
    if source == "auto":
        if caps.statement_digests:
            chosen = "digest"
        elif caps.slow_log_table:
            chosen = "slow_log"
        else:
            raise CapabilityError(_no_slow_source_message(caps))

    if chosen == "digest":
        caps.require(
            "statement_digests",
            "performance_schema statement digests are unavailable. "
            + _no_slow_source_message(caps),
        )
        return _digest_report(session, top)

    if chosen == "slow_log":
        caps.require(
            "slow_log_table",
            "the slow log is not readable over SQL. " + _no_slow_source_message(caps),
        )
        return _slow_log_report(session, top)

    raise ValueError(f"unknown source {source!r}; expected 'auto', 'digest', or 'slow_log'")


def _no_slow_source_message(caps: Any) -> str:
    lines = ["No slow-query source is readable on this server."]
    if not caps.performance_schema:
        lines.append(
            "- performance_schema is OFF. Turn it on (parameter group change plus a "
            "restart) to get statement digests."
        )
    if not caps.slow_query_log:
        lines.append("- slow_query_log is OFF, so nothing is being recorded.")
    elif "TABLE" not in caps.log_output:
        lines.append(
            f"- slow_query_log writes to {caps.log_output or 'FILE'}, which SQL cannot "
            "read. Either set log_output=TABLE, or fetch the file out of band — on RDS: "
            "`aws rds download-db-log-file-portion --db-instance-identifier <id> "
            "--log-file-name slowquery/mysql-slowquery.log`."
        )
    return "\n".join(lines)


def _digest_report(session: Session, top: int) -> str:
    rows, _ = run(
        session.conn,
        """
        SELECT SCHEMA_NAME AS `schema`,
               COUNT_STAR AS execs,
               ROUND(SUM_TIMER_WAIT / 1000000000000, 2) AS total_sec,
               ROUND(AVG_TIMER_WAIT / 1000000000, 2) AS avg_ms,
               ROUND(MAX_TIMER_WAIT / 1000000000, 2) AS max_ms,
               SUM_ROWS_EXAMINED AS rows_examined,
               SUM_ROWS_SENT AS rows_sent,
               SUM_NO_INDEX_USED AS no_index_used,
               SUM_CREATED_TMP_DISK_TABLES AS tmp_disk_tables,
               DIGEST_TEXT AS statement
        FROM performance_schema.events_statements_summary_by_digest
        WHERE SCHEMA_NAME IS NOT NULL AND SCHEMA_NAME NOT IN %s
        ORDER BY SUM_TIMER_WAIT DESC
        LIMIT %s
        """,
        (_SYSTEM_SCHEMAS, top),
    )

    parts = [
        f"**profile:** `{session.profile.name}`  **source:** performance_schema digests",
        "_Digests aggregate since the last server restart or counter reset, not a time "
        "window. `no_index_used` counts executions that scanned without an index._",
    ]
    scanners = [r for r in rows if (r.get("no_index_used") or 0) > 0]
    if scanners:
        parts.append(
            "**Statements running without an index:** "
            + ", ".join(
                f"`{(r['statement'] or '')[:60]}…` ({r['no_index_used']:,}x)"
                for r in scanners[:5]
            )
        )
    return "\n\n".join(parts) + "\n\n" + render(rows)


def _slow_log_report(session: Session, top: int) -> str:
    rows, _ = run(
        session.conn,
        """
        SELECT start_time, user_host, query_time, lock_time,
               rows_sent, rows_examined, db, sql_text
        FROM mysql.slow_log
        ORDER BY query_time DESC
        LIMIT %s
        """,
        (top,),
    )
    header = (
        f"**profile:** `{session.profile.name}`  **source:** `mysql.slow_log`  "
        f"**long_query_time:** {session.caps.long_query_time}s"
    )
    return header + "\n\n" + render(rows)


def table_stats(
    rt: Runtime,
    database: str | None = None,
    top: int = 25,
    order_by: str = "size",
    profile: str | None = None,
) -> str:
    session = rt.session(profile)
    schema = database or session.profile.database

    order_column = {
        "size": "(DATA_LENGTH + INDEX_LENGTH)",
        "rows": "TABLE_ROWS",
        "fragmentation": "DATA_FREE",
    }.get(order_by)
    if order_column is None:
        raise ValueError(
            f"unknown order_by {order_by!r}; expected 'size', 'rows', or 'fragmentation'"
        )

    sql = f"""
        SELECT TABLE_SCHEMA AS `schema`, TABLE_NAME AS `table`, ENGINE AS engine,
               TABLE_ROWS AS est_rows,
               ROUND(DATA_LENGTH / 1024 / 1024, 1) AS data_mb,
               ROUND(INDEX_LENGTH / 1024 / 1024, 1) AS index_mb,
               ROUND(DATA_FREE / 1024 / 1024, 1) AS free_mb,
               ROUND(INDEX_LENGTH / NULLIF(DATA_LENGTH, 0), 2) AS index_ratio,
               AUTO_INCREMENT AS auto_increment
        FROM information_schema.TABLES
        WHERE TABLE_TYPE = 'BASE TABLE'
          AND TABLE_SCHEMA {'= %s' if schema else 'NOT IN %s'}
        ORDER BY {order_column} DESC
        LIMIT %s
    """
    args = (schema, top) if schema else (_SYSTEM_SCHEMAS, top)
    rows, _ = run(session.conn, sql, args)

    parts = [
        f"**profile:** `{session.profile.name}`"
        + (f"  **database:** `{schema}`" if schema else "")
        + f"  **ordered by:** {order_by}",
        "_`est_rows` is the optimiser's estimate from InnoDB sampling, not an exact "
        "count — it can be off by a wide margin, but it is the number the planner uses._",
    ]
    return "\n\n".join(parts) + "\n\n" + render(rows)


def index_report(
    rt: Runtime,
    database: str | None = None,
    table: str | None = None,
    profile: str | None = None,
) -> str:
    """Indexes that cost writes without paying for themselves."""
    session = rt.session(profile)
    schema = database or session.profile.database
    if not schema:
        raise ValueError("no database given and the profile does not set one")

    parts = [f"# Index report for `{schema}`"]

    if session.caps.index_io_stats:
        sql = """
            SELECT OBJECT_NAME AS `table`, INDEX_NAME AS index_name,
                   COUNT_STAR AS `reads`
            FROM performance_schema.table_io_waits_summary_by_index_usage
            WHERE OBJECT_SCHEMA = %s AND INDEX_NAME IS NOT NULL
              AND INDEX_NAME <> 'PRIMARY' AND COUNT_STAR = 0
        """
        args: list[Any] = [schema]
        if table:
            sql += " AND OBJECT_NAME = %s"
            args.append(table)
        sql += " ORDER BY OBJECT_NAME, INDEX_NAME"
        unused, _ = run(session.conn, sql, tuple(args))
        parts.append(
            "## Never-read indexes\n"
            "_Counted since the last restart, so a young uptime makes this misleading. "
            "Check `SHOW GLOBAL STATUS LIKE 'Uptime'` before acting._\n\n"
            + render(unused)
        )
    else:
        parts.append(
            "## Never-read indexes\n_Unavailable: performance_schema index I/O stats "
            "are off, so read counts per index are not collected._"
        )

    dup_sql = """
        SELECT TABLE_NAME AS `table`, INDEX_NAME AS index_name,
               GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX) AS columns
        FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = %s
    """
    dup_args: list[Any] = [schema]
    if table:
        dup_sql += " AND TABLE_NAME = %s"
        dup_args.append(table)
    dup_sql += " GROUP BY TABLE_NAME, INDEX_NAME ORDER BY TABLE_NAME, columns"
    all_indexes, _ = run(session.conn, dup_sql, tuple(dup_args))

    redundant = _find_redundant(all_indexes)
    parts.append(
        "## Redundant indexes\n"
        "_An index is redundant when its columns are a leftmost prefix of another "
        "index, which can already serve the same lookups._\n\n" + render(redundant)
    )
    return "\n\n".join(parts)


def _find_redundant(indexes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_table: dict[str, list[dict[str, Any]]] = {}
    for row in indexes:
        by_table.setdefault(row["table"], []).append(row)

    findings: list[dict[str, Any]] = []
    for table, rows in by_table.items():
        for candidate in rows:
            cols = (candidate["columns"] or "").split(",")
            for other in rows:
                if other["index_name"] == candidate["index_name"]:
                    continue
                other_cols = (other["columns"] or "").split(",")
                if len(other_cols) <= len(cols):
                    continue
                if other_cols[: len(cols)] == cols:
                    findings.append(
                        {
                            "table": table,
                            "redundant_index": candidate["index_name"],
                            "columns": candidate["columns"],
                            "covered_by": other["index_name"],
                            "covering_columns": other["columns"],
                        }
                    )
                    break
    return findings


_HEALTH_STATUS = (
    "Threads_running",
    "Threads_connected",
    "Max_used_connections",
    "Aborted_connects",
    "Aborted_clients",
    "Slow_queries",
    "Created_tmp_disk_tables",
    "Created_tmp_tables",
    "Innodb_buffer_pool_reads",
    "Innodb_buffer_pool_read_requests",
    "Innodb_row_lock_waits",
    "Innodb_row_lock_time_avg",
    "Uptime",
)


def server_status(
    rt: Runtime, pattern: str | None = None, profile: str | None = None
) -> str:
    session = rt.session(profile)

    if pattern:
        status, _ = run(
            session.conn,
            "SELECT VARIABLE_NAME AS name, VARIABLE_VALUE AS value "
            "FROM information_schema.GLOBAL_STATUS WHERE VARIABLE_NAME LIKE %s "
            "ORDER BY VARIABLE_NAME",
            (pattern,),
        )
        variables, _ = run(
            session.conn,
            "SELECT VARIABLE_NAME AS name, VARIABLE_VALUE AS value "
            "FROM information_schema.GLOBAL_VARIABLES WHERE VARIABLE_NAME LIKE %s "
            "ORDER BY VARIABLE_NAME",
            (pattern,),
        )
        return (
            f"# Matching `{pattern}` on `{session.profile.name}`\n\n"
            f"## Status\n{render(status)}\n\n## Variables\n{render(variables)}"
        )

    rows, _ = run(
        session.conn,
        "SELECT VARIABLE_NAME AS name, VARIABLE_VALUE AS value "
        "FROM information_schema.GLOBAL_STATUS WHERE VARIABLE_NAME IN %s",
        (_HEALTH_STATUS,),
    )
    # MariaDB returns these names upper-cased from information_schema while MySQL
    # preserves the documented mixed case; the IN filter above matches either way
    # under a case-insensitive collation, so only the lookup needs normalising.
    values = {str(r["name"]).upper(): r["value"] for r in rows}
    max_conn, _ = run(session.conn, "SELECT @@max_connections AS v")

    derived = _health_summary(values, max_conn[0]["v"] if max_conn else None)
    return (
        f"# Health of `{session.profile.name}`\n\n"
        f"**version:** {session.caps.version}\n\n"
        f"{render(derived)}\n\n"
        "_Counters are cumulative since the last restart. Pass a `pattern` such as "
        "`'Innodb%'` to look up specific status variables or settings._"
    )


def _health_summary(values: dict[str, Any], max_connections: Any) -> list[dict[str, Any]]:
    def get(key: str, default: Any = None) -> Any:
        return values.get(key.upper(), default)

    def num(key: str) -> float:
        try:
            return float(get(key, 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    # Read-ahead loads pages without a matching logical request, so on a server
    # that has just started, reads can exceed requests and the usual formula goes
    # negative. That is a statement about the sample, not about the buffer pool.
    reads = num("Innodb_buffer_pool_reads")
    requests = num("Innodb_buffer_pool_read_requests")
    if requests < 10_000 or reads > requests:
        hit_rate = None
        hit_note = (
            f"too few reads to judge ({requests:,.0f} requests since restart) — "
            "let the server warm up first"
        )
    else:
        hit_rate = (1 - reads / requests) * 100
        hit_note = "below ~99% suggests the working set exceeds the buffer pool"

    tmp_total = num("Created_tmp_tables")
    tmp_disk = num("Created_tmp_disk_tables")
    disk_ratio = (tmp_disk / tmp_total * 100) if tmp_total else None

    rows: list[dict[str, Any]] = [
        {
            "metric": "Buffer pool hit rate",
            "value": f"{hit_rate:.2f}%" if hit_rate is not None else "n/a",
            "reading": hit_note,
        },
        {
            "metric": "Threads running",
            "value": get("Threads_running", "n/a"),
            "reading": "sustained high values mean queries are queueing on CPU or locks",
        },
        {
            "metric": "Connections",
            "value": f"{get('Threads_connected', '?')} of {max_connections}"
            f" (peak {get('Max_used_connections', '?')})",
            "reading": "approaching the maximum causes connection errors in clients",
        },
        {
            "metric": "Temp tables on disk",
            "value": f"{disk_ratio:.1f}%" if disk_ratio is not None else "n/a",
            "reading": "a high share points at sorts or joins that spill to disk",
        },
        {
            "metric": "Row lock waits",
            "value": get("Innodb_row_lock_waits", "n/a"),
            "reading": f"average wait {get('Innodb_row_lock_time_avg', '?')}ms",
        },
        {
            "metric": "Slow queries",
            "value": get("Slow_queries", "n/a"),
            "reading": "statements exceeding long_query_time",
        },
        {
            "metric": "Aborted connects",
            "value": get("Aborted_connects", "n/a"),
            "reading": "failed handshakes: bad credentials, TLS mismatch, or timeouts",
        },
        {
            "metric": "Uptime",
            "value": f"{num('Uptime') / 3600:.1f} h",
            "reading": "all counters above accumulate over this period",
        },
    ]
    return rows


def replication_status(rt: Runtime, profile: str | None = None) -> str:
    session = rt.session(profile)
    privilege = session.caps.replication_privilege
    session.caps.require(
        "has_replication_grant",
        f"this user lacks the {privilege} privilege, which this server requires to "
        "read replication status. Use suggest_statement('create_readonly_user') for "
        "the full grant set.",
    )
    sql = session.engine.replication_sql(session.caps)
    try:
        rows, _ = run(session.conn, sql)
    except pymysql.MySQLError as exc:
        # 1227 is a privilege refusal the grant text did not predict. Report the
        # privilege the server wants rather than the raw error.
        if (exc.args[0] if exc.args else None) == 1227:
            raise CapabilityError(
                f"the server refused `{sql.strip()}`: this user needs the {privilege} "
                "privilege. Use suggest_statement('create_readonly_user') for the "
                "full grant set."
            ) from exc
        raise
    if not rows:
        return (
            f"**profile:** `{session.profile.name}`\n\n"
            f"`{sql}` returned nothing: this server is not configured as a replica."
        )
    # One wide row reads far better vertically than as a table.
    row = rows[0]
    lines = [f"# Replication on `{session.profile.name}`", f"_source: `{sql}`_", ""]
    interesting = [
        k
        for k in row
        if any(
            token in k.lower()
            for token in ("running", "error", "behind", "state", "log_file", "pos", "host")
        )
    ]
    for key in interesting:
        lines.append(f"- **{key}**: {row[key]}")
    return "\n".join(lines)
