"""FastMCP entry point: tool registration and error presentation.

Tool bodies live in ``tools/``. This module's job is to describe each tool to the
model, convert the project's exceptions into readable messages, and keep the
read-only contract visible in the tool descriptions themselves.
"""

from __future__ import annotations

import logging
import sys

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from rds_mcp import __version__
from rds_mcp.config import ConfigError
from rds_mcp.connection import ConnectionError_
from rds_mcp.engines.base import CapabilityError
from rds_mcp.guard import GuardError
from rds_mcp.runtime import Runtime
from rds_mcp.secrets import SecretError, describe_ref
from rds_mcp.tools import advise, diagnostics, query, schema

log = logging.getLogger("rds_mcp")

mcp = MCPServer(
    "rds-mcp",
    version=__version__,
    instructions=(
        "Read-only access to MySQL/MariaDB databases for diagnosing performance "
        "problems. This server never modifies data or schema: statements that would "
        "write are rejected, and every query runs in a read-only transaction that is "
        "rolled back.\n\n"
        "When a change is needed, call suggest_statement to produce SQL for the user "
        "to run in their own client.\n\n"
        "For a slow or timing-out query, a productive order is: active_queries to see "
        "what is running, blocking_locks to rule out contention, index_check on the "
        "filtered columns, then explain_query to confirm the access path."
    ),
)

_runtime = Runtime()

# Every tool in this server reads. Declaring it lets a client surface the
# guarantee, and keeps the contract stated in one place rather than per tool.
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)

# Exceptions that carry a message written for a human; anything else is a bug and
# should surface with its traceback in the server log.
_EXPECTED = (
    ConfigError,
    ConnectionError_,
    SecretError,
    GuardError,
    CapabilityError,
    ValueError,
)


def _guarded(fn, *args, **kwargs) -> str:
    try:
        return fn(*args, **kwargs)
    except _EXPECTED as exc:
        return f"**Error:** {exc}"
    except Exception as exc:
        log.exception("unhandled error in %s", getattr(fn, "__name__", fn))
        return f"**Unexpected error:** {type(exc).__name__}: {exc}"


# --- connectivity -----------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
def list_profiles() -> str:
    """List configured database profiles and whether each one is reachable.

    Shows the credential *source* for each profile, never the credential itself.
    Start here when you do not know which profile names exist.
    """

    def body() -> str:
        from rds_mcp.connection import port_is_open

        config = _runtime.config
        lines = ["| profile | engine | address | port open | database | credential |"]
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for name, profile in sorted(config.profiles.items()):
            marker = " (default)" if name == config.default_profile else ""
            reachable = "yes" if port_is_open(profile.host, profile.port) else "**no**"
            lines.append(
                f"| `{name}`{marker} | {profile.engine} | {profile.address} | "
                f"{reachable} | {profile.database or '—'} | "
                f"`{describe_ref(profile.password_ref)}` |"
            )

        closed = [
            p
            for p in config.profiles.values()
            if not port_is_open(p.host, p.port) and p.tunnel_hint
        ]
        if closed:
            lines.append("")
            lines.append("Profiles whose port is closed, and how to open them:")
            for profile in closed:
                lines.append(f"- `{profile.name}`: `{profile.tunnel_hint}`")
        return "\n".join(lines)

    return _guarded(body)


@mcp.tool(annotations=READ_ONLY)
def check_connection(profile: str | None = None) -> str:
    """Connect to a profile and report the server version and what it can be asked.

    Use this first in an investigation: it surfaces disabled features (such as
    performance_schema) and missing privileges that would otherwise make later
    tools fail in confusing ways.
    """

    def body() -> str:
        session = _runtime.session(profile)
        caps = session.caps
        lines = [
            f"# `{session.profile.name}` — connected",
            f"**server:** {caps.version} ({caps.flavor})",
            f"**address:** {session.profile.address}  "
            f"**user:** {session.profile.user}  "
            f"**database:** {session.profile.database or '—'}",
            "",
            "| capability | state |",
            "| --- | --- |",
            f"| performance_schema | {_yn(caps.performance_schema)} |",
            f"| statement digests | {_yn(caps.statement_digests)} |",
            f"| index I/O stats | {_yn(caps.index_io_stats)} |",
            f"| slow query log | {_yn(caps.slow_query_log)} (output: {caps.log_output or '—'}) |",
            f"| slow log readable via SQL | {_yn(caps.slow_log_table)} |",
            f"| long_query_time | {caps.long_query_time}s |",
            f"| InnoDB transactions view | {_yn(caps.innodb_trx)} |",
            f"| lock waits source | {caps.lock_waits_source or '**none**'} |",
            f"| PROCESS privilege | {_yn(caps.has_process_grant)} |",
            # Named from the probe, not hardcoded: MariaDB 10.5+ needs SLAVE
            # MONITOR here, and printing the wrong name sends the user to a
            # GRANT that will not fix it.
            f"| {caps.replication_privilege} privilege | {_yn(caps.has_replication_grant)} |",
        ]
        if caps.notes:
            lines += ["", "## Limitations on this server"]
            lines += [f"- {note}" for note in caps.notes]
        return "\n".join(lines)

    return _guarded(body)


def _yn(value: bool) -> str:
    return "yes" if value else "**no**"


@mcp.tool(annotations=READ_ONLY)
def reload_config() -> str:
    """Re-read the profile config and drop cached connections.

    Call after editing profiles.yaml so changes take effect without restarting.
    """

    def body() -> str:
        _runtime.reload()
        return "Reloaded. Profiles: " + ", ".join(sorted(_runtime.config.profiles))

    return _guarded(body)


# --- schema -----------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
def list_databases(profile: str | None = None) -> str:
    """List databases on the server with their object counts and sizes."""
    return _guarded(schema.list_databases, _runtime, profile)


@mcp.tool(annotations=READ_ONLY)
def list_tables(
    database: str | None = None,
    pattern: str | None = None,
    profile: str | None = None,
) -> str:
    """List tables and views with estimated rows and size on disk.

    The `type` column distinguishes BASE TABLE from VIEW; row estimates are
    meaningless for views. `pattern` accepts SQL LIKE syntax, e.g. 'user%'.
    """
    return _guarded(schema.list_tables, _runtime, database, pattern, profile)


@mcp.tool(annotations=READ_ONLY)
def describe_table(
    table: str, database: str | None = None, profile: str | None = None
) -> str:
    """Describe a table's columns, indexes, foreign keys, and DDL.

    If the object is a view, reports its algorithm (MERGE / TEMPTABLE /
    UNDEFINED) and underlying tables instead — a TEMPTABLE view is materialised
    before the outer query runs and cannot use the base tables' indexes, which
    is a common and easily missed cause of slow queries against a view.
    """
    return _guarded(schema.describe_table, _runtime, table, database, profile)


@mcp.tool(annotations=READ_ONLY)
def index_check(
    table: str,
    columns: list[str],
    database: str | None = None,
    profile: str | None = None,
) -> str:
    """Check whether an index can serve a lookup on the given columns.

    Answers the question directly with yes / partial / no, accounting for
    leftmost-prefix rules, and emits the ALTER TABLE to add the missing index
    when the answer is no. Use this when a query filters or joins on a column
    and you suspect a full table scan.
    """
    return _guarded(schema.index_check, _runtime, table, columns, database, profile)


# --- query ------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
def run_query(
    sql: str,
    profile: str | None = None,
    max_rows: int | None = None,
    format: str = "markdown",
) -> str:
    """Run a read-only SQL statement.

    Accepts SELECT, WITH ... SELECT, SHOW, DESCRIBE, and EXPLAIN. Anything that
    could write is rejected. A LIMIT is added automatically when absent.
    `format` is 'markdown' or 'json'.
    """
    return _guarded(query.run_query, _runtime, sql, profile, max_rows, format)


@mcp.tool(annotations=READ_ONLY)
def explain_query(sql: str, profile: str | None = None, analyze: bool = False) -> str:
    """Show the optimiser's plan for a statement, highlighting full scans.

    Pass the statement itself, without EXPLAIN — including UPDATE or DELETE,
    which are planned but never executed. `analyze=true` additionally runs the
    statement to compare estimated against real row counts, and is therefore
    permitted for SELECT only.
    """
    return _guarded(query.explain_query, _runtime, sql, profile, analyze)


# --- diagnostics ------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
def active_queries(
    min_seconds: int = 0, include_sleeping: bool = False, profile: str | None = None
) -> str:
    """Show currently running statements, longest first.

    Set `min_seconds` to filter out short queries when hunting for a stuck one.
    """
    return _guarded(
        diagnostics.active_queries, _runtime, min_seconds, include_sleeping, profile
    )


@mcp.tool(annotations=READ_ONLY)
def blocking_locks(profile: str | None = None) -> str:
    """Show transactions waiting on locks and which transaction blocks them.

    An empty result means contention is not the problem and the query's own work
    is the cost — look at explain_query and index_check next.
    """
    return _guarded(diagnostics.blocking_locks, _runtime, profile)


@mcp.tool(annotations=READ_ONLY)
def slow_queries(top: int = 20, source: str = "auto", profile: str | None = None) -> str:
    """List the slowest statements from performance_schema digests or the slow log.

    `source` is 'auto', 'digest', or 'slow_log'. When neither source is readable,
    explains exactly which server setting to change.
    """
    return _guarded(diagnostics.slow_queries, _runtime, top, source, profile)


@mcp.tool(annotations=READ_ONLY)
def table_stats(
    database: str | None = None,
    top: int = 25,
    order_by: str = "size",
    profile: str | None = None,
) -> str:
    """Show table sizes, row estimates, and fragmentation.

    `order_by` is 'size', 'rows', or 'fragmentation'. Useful for judging whether
    a full scan is plausibly the cause of a slow query.
    """
    return _guarded(diagnostics.table_stats, _runtime, database, top, order_by, profile)


@mcp.tool(annotations=READ_ONLY)
def index_report(
    database: str | None = None, table: str | None = None, profile: str | None = None
) -> str:
    """Find never-read and redundant indexes, which cost write throughput."""
    return _guarded(diagnostics.index_report, _runtime, database, table, profile)


@mcp.tool(annotations=READ_ONLY)
def server_status(pattern: str | None = None, profile: str | None = None) -> str:
    """Summarise server health, or look up status variables matching a pattern.

    Without a pattern, reports buffer pool hit rate, connection usage, temp
    tables on disk, and lock waits, each with a note on how to read it. With a
    pattern (SQL LIKE syntax, e.g. 'Innodb%'), returns matching status variables
    and settings.
    """
    return _guarded(diagnostics.server_status, _runtime, pattern, profile)


@mcp.tool(annotations=READ_ONLY)
def replication_status(profile: str | None = None) -> str:
    """Report replica status, including lag and any replication errors."""
    return _guarded(diagnostics.replication_status, _runtime, profile)


# --- advisory ---------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
def suggest_statement(
    kind: str,
    table: str | None = None,
    columns: list[str] | None = None,
    database: str | None = None,
    username: str | None = None,
    thread_id: int | None = None,
    privileges: str | None = None,
    host: str = "%",
) -> str:
    """Generate SQL for the user to run themselves. This server never executes it.

    `kind` is one of:
      - 'add_index'            needs table, columns, database
      - 'create_readonly_user' needs username; database optional (defaults to all)
      - 'kill_query'           needs thread_id
      - 'grant'                needs username, privileges; database optional
    """

    def body() -> str:
        if kind == "add_index":
            if not (table and columns):
                raise ValueError("add_index needs 'table' and 'columns'")
            db = database or _runtime.profile(None).database
            if not db:
                raise ValueError("add_index needs 'database'")
            return (
                f"```sql\n{advise.add_index_statement(db, table, columns)}\n```\n\n"
                "Confirm it helps first with `explain_query` on the affected statement. "
                "On a large table, adding an index still copies or rebuilds data — plan "
                "for the load.\n\n" + advise.NEVER_EXECUTED
            )

        if kind == "create_readonly_user":
            if not username:
                raise ValueError("create_readonly_user needs 'username'")
            sql, password = advise.create_readonly_user_statement(
                username, database or "*", host
            )
            return (
                f"```sql\n{sql}\n```\n\n"
                f"**Generated password:** `{password}`\n\n"
                "Store it in your password manager now; it is not saved anywhere. "
                "Then point a profile's `password_ref` at it.\n\n" + advise.NEVER_EXECUTED
            )

        if kind == "kill_query":
            if thread_id is None:
                raise ValueError("kill_query needs 'thread_id'")
            return (
                f"```sql\n{advise.kill_query_statement(thread_id)}\n```\n\n"
                + advise.NEVER_EXECUTED
            )

        if kind == "grant":
            if not (username and privileges):
                raise ValueError("grant needs 'username' and 'privileges'")
            return (
                f"```sql\n{advise.grant_statement(username, database or '*', privileges, host)}\n```"
                "\n\n" + advise.NEVER_EXECUTED
            )

        raise ValueError(
            f"unknown kind {kind!r}; expected 'add_index', 'create_readonly_user', "
            "'kill_query', or 'grant'"
        )

    return _guarded(body)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        mcp.run()
    finally:
        _runtime.close()


if __name__ == "__main__":
    main()
