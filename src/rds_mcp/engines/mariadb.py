"""MariaDB / MySQL dialect: capability probing and diagnostic SQL.

The two forks diverged in exactly the places this server cares about — lock
inspection, replication naming, the ``sys`` schema — so nothing here assumes a
feature exists. ``probe`` establishes the facts once per connection and every
query builder below branches on the result.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import pymysql

from rds_mcp.engines.base import Capabilities

log = logging.getLogger(__name__)

_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")


class MariaDBEngine:
    name = "mariadb"

    def probe(self, conn: pymysql.connections.Connection) -> Capabilities:
        caps = Capabilities()
        with conn.cursor() as cur:
            caps.version = _scalar(cur, "SELECT VERSION()") or ""
            caps.flavor = "mariadb" if "mariadb" in caps.version.lower() else "mysql"
            match = _VERSION_RE.match(caps.version)
            caps.version_tuple = tuple(int(g) for g in match.groups()) if match else ()

            caps.performance_schema = _truthy(_scalar(cur, "SELECT @@performance_schema"))
            caps.slow_query_log = _truthy(_scalar(cur, "SELECT @@slow_query_log"))
            caps.log_output = (_scalar(cur, "SELECT @@log_output") or "").upper()
            long_query_time = _scalar(cur, "SELECT @@long_query_time")
            caps.long_query_time = float(long_query_time) if long_query_time is not None else None

            slow_log_state = _probe_table(cur, "mysql", "slow_log")
            caps.slow_log_table = "TABLE" in caps.log_output and slow_log_state == OK
            caps.denied.update({"mysql.slow_log": slow_log_state == DENIED})

            if caps.performance_schema:
                digest_state = _probe_table(
                    cur, "performance_schema", "events_statements_summary_by_digest"
                )
                index_io_state = _probe_table(
                    cur, "performance_schema", "table_io_waits_summary_by_index_usage"
                )
                caps.statement_digests = digest_state == OK
                caps.index_io_stats = index_io_state == OK
                caps.denied.update(
                    {
                        "performance_schema.digests": digest_state == DENIED,
                        "performance_schema.index_io": index_io_state == DENIED,
                    }
                )

            caps.innodb_trx = _table_exists(cur, "information_schema", "innodb_trx")
            caps.lock_waits_source = _detect_lock_source(cur, caps)
            caps.view_table_usage = _table_exists(
                cur, "information_schema", "view_table_usage"
            )

            caps.grants = _grants(cur)
            joined = " ".join(caps.grants).upper()
            caps.has_process_grant = "PROCESS" in joined or "ALL PRIVILEGES" in joined
            caps.replication_privilege = _replication_privilege(caps)
            caps.has_replication_grant = (
                caps.replication_privilege in joined
                or "ALL PRIVILEGES" in joined
                or "SUPER" in joined
            )

        _add_notes(caps)
        return caps

    # -- statement builders -------------------------------------------------

    def processlist_sql(self, caps: Capabilities, include_sleeping: bool) -> str:
        """Long-running statements, enriched with transaction state when visible."""
        where = ["p.COMMAND <> 'Daemon'", "p.ID <> CONNECTION_ID()"]
        if not include_sleeping:
            where.append("p.COMMAND <> 'Sleep'")

        if caps.innodb_trx:
            return f"""
                SELECT p.ID AS thread_id, p.USER AS user, p.HOST AS host, p.DB AS db,
                       p.COMMAND AS command, p.TIME AS seconds, p.STATE AS state,
                       t.trx_state AS trx_state,
                       TIMESTAMPDIFF(SECOND, t.trx_started, NOW()) AS trx_seconds,
                       t.trx_rows_modified AS rows_modified,
                       p.INFO AS statement
                FROM information_schema.PROCESSLIST p
                LEFT JOIN information_schema.INNODB_TRX t ON t.trx_mysql_thread_id = p.ID
                WHERE {' AND '.join(where)} AND p.TIME >= %s
                ORDER BY p.TIME DESC
            """
        return f"""
            SELECT p.ID AS thread_id, p.USER AS user, p.HOST AS host, p.DB AS db,
                   p.COMMAND AS command, p.TIME AS seconds, p.STATE AS state,
                   p.INFO AS statement
            FROM information_schema.PROCESSLIST p
            WHERE {' AND '.join(where)} AND p.TIME >= %s
            ORDER BY p.TIME DESC
        """

    def lock_waits_sql(self, caps: Capabilities) -> str:
        """Blocker/waiter pairs, from whichever view this server provides."""
        if caps.lock_waits_source == "innodb_lock_waits":
            # MariaDB < 10.6 and MySQL 5.7.
            return """
                SELECT w.requesting_trx_id AS waiting_trx,
                       rt.trx_mysql_thread_id AS waiting_thread,
                       rt.trx_query AS waiting_statement,
                       TIMESTAMPDIFF(SECOND, rt.trx_wait_started, NOW()) AS waiting_seconds,
                       w.blocking_trx_id AS blocking_trx,
                       bt.trx_mysql_thread_id AS blocking_thread,
                       bt.trx_query AS blocking_statement,
                       bt.trx_state AS blocking_state
                FROM information_schema.INNODB_LOCK_WAITS w
                JOIN information_schema.INNODB_TRX rt ON rt.trx_id = w.requesting_trx_id
                JOIN information_schema.INNODB_TRX bt ON bt.trx_id = w.blocking_trx_id
                ORDER BY waiting_seconds DESC
            """
        if caps.lock_waits_source == "data_lock_waits":
            # MySQL 8 and MariaDB 11.
            return """
                SELECT w.REQUESTING_ENGINE_TRANSACTION_ID AS waiting_trx,
                       rt.trx_mysql_thread_id AS waiting_thread,
                       rt.trx_query AS waiting_statement,
                       TIMESTAMPDIFF(SECOND, rt.trx_wait_started, NOW()) AS waiting_seconds,
                       w.BLOCKING_ENGINE_TRANSACTION_ID AS blocking_trx,
                       bt.trx_mysql_thread_id AS blocking_thread,
                       bt.trx_query AS blocking_statement,
                       bt.trx_state AS blocking_state
                FROM performance_schema.data_lock_waits w
                JOIN information_schema.INNODB_TRX rt
                     ON rt.trx_id = w.REQUESTING_ENGINE_TRANSACTION_ID
                JOIN information_schema.INNODB_TRX bt
                     ON bt.trx_id = w.BLOCKING_ENGINE_TRANSACTION_ID
                ORDER BY waiting_seconds DESC
            """
        raise AssertionError("lock_waits_sql called without a usable source")

    def replication_sql(self, caps: Capabilities) -> str:
        """MariaDB 10.5+ and MySQL 8.0.22+ renamed SLAVE to REPLICA."""
        if caps.flavor == "mariadb":
            renamed = caps.version_tuple >= (10, 5, 0)
        else:
            renamed = caps.version_tuple >= (8, 0, 22)
        return "SHOW REPLICA STATUS" if renamed else "SHOW SLAVE STATUS"


def _scalar(cur: Any, sql: str) -> Any:
    try:
        cur.execute(sql)
        row = cur.fetchone()
    except pymysql.MySQLError as exc:
        log.debug("probe query failed (%s): %s", sql, exc)
        return None
    if not row:
        return None
    return next(iter(row.values()))


def _truthy(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().upper() in ("1", "ON", "YES", "TRUE")


# Outcomes of probing one diagnostic table.
OK = "ok"
DENIED = "denied"
MISSING = "missing"

_ACCESS_DENIED = (1142, 1143, 1044, 1045)
_NO_SUCH_TABLE = (1146, 1109, 1049)


def _probe_table(cur: Any, schema: str, table: str) -> str:
    """Can this user actually read this table?

    Deliberately a real SELECT rather than an information_schema lookup:
    information_schema.TABLES hides rows the user has no privilege on, so a
    missing table and an ungranted one look identical there. Telling them apart
    is the difference between "enable this feature" and "grant this privilege".
    """
    try:
        cur.execute(f"SELECT 1 FROM `{schema}`.`{table}` LIMIT 1")
        cur.fetchall()
        return OK
    except pymysql.MySQLError as exc:
        code = exc.args[0] if exc.args else None
        if code in _ACCESS_DENIED:
            return DENIED
        if code in _NO_SUCH_TABLE:
            return MISSING
        log.debug("probing %s.%s failed: %s", schema, table, exc)
        return MISSING


def _table_exists(cur: Any, schema: str, table: str) -> bool:
    return _probe_table(cur, schema, table) == OK


def _detect_lock_source(cur: Any, caps: Capabilities) -> str | None:
    """MariaDB dropped INNODB_LOCK_WAITS in 10.6; MySQL 8 uses data_lock_waits."""
    if not caps.innodb_trx:
        return None
    if _table_exists(cur, "information_schema", "innodb_lock_waits"):
        return "innodb_lock_waits"
    if caps.performance_schema and _table_exists(
        cur, "performance_schema", "data_lock_waits"
    ):
        return "data_lock_waits"
    return None



def _replication_privilege(caps: Capabilities) -> str:
    """Which privilege lets this server's user read replica status.

    MariaDB 10.5 split REPLICATION CLIENT into BINLOG MONITOR (the binary logs)
    and SLAVE MONITOR (replica status), and kept REPLICATION CLIENT as an alias
    for BINLOG MONITOR alone. So on 10.5+ a user granted REPLICATION CLIENT
    still cannot run SHOW REPLICA STATUS, and SHOW GRANTS reports the privilege
    they do have under its new name -- which is why matching on the granted text
    alone silently reports the wrong answer.
    """
    if caps.flavor == "mariadb" and caps.version_tuple >= (10, 5):
        return "SLAVE MONITOR"
    return "REPLICATION CLIENT"


def _grants(cur: Any) -> list[str]:
    try:
        cur.execute("SHOW GRANTS")
        return [next(iter(row.values())) for row in cur.fetchall() or []]
    except pymysql.MySQLError as exc:
        log.debug("could not read grants: %s", exc)
        return []


def _add_notes(caps: Capabilities) -> None:
    """Turn missing capabilities into advice, gathered once for check_connection."""
    if not caps.performance_schema:
        caps.notes.append(
            "performance_schema is OFF: slow-query digests and index usage stats are "
            "unavailable. Enable the performance_schema parameter (needs a restart)."
        )
    elif caps.denied.get("performance_schema.digests") or caps.denied.get(
        "performance_schema.index_io"
    ):
        caps.notes.append(
            "performance_schema is ON but this user cannot read it, so slow-query "
            "digests and index usage stats are unavailable. Fix with: "
            "GRANT SELECT ON performance_schema.* TO <user>."
        )

    if not caps.slow_query_log:
        caps.notes.append("slow_query_log is OFF, so no slow queries are being recorded.")
    elif "TABLE" not in caps.log_output:
        caps.notes.append(
            f"slow_query_log writes to {caps.log_output or 'FILE'}, which is not readable "
            "over SQL. Either set log_output=TABLE, or read the log out of band "
            "(for RDS: aws rds download-db-log-file-portion)."
        )
    elif caps.denied.get("mysql.slow_log"):
        caps.notes.append(
            "the slow log is written to mysql.slow_log but this user cannot read it. "
            "Fix with: GRANT SELECT ON mysql.slow_log TO <user>."
        )
    if caps.lock_waits_source is None:
        caps.notes.append(
            "no lock-wait view is available on this server, so blocking_locks can only "
            "infer waits from the process list."
        )
    if not caps.has_process_grant:
        caps.notes.append(
            "this user lacks the PROCESS privilege, so the process list shows only its "
            "own connections. GRANT PROCESS ON *.* to see all activity."
        )
    if not caps.has_replication_grant:
        caps.notes.append(
            "this user lacks REPLICATION CLIENT, so replication_status is unavailable."
        )
