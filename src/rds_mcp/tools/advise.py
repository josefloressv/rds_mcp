"""Statements this server deliberately will not run.

Everything here returns SQL as *text*. When an investigation concludes that a
change is needed, the change is made by a human in a SQL client — the server
stays read-only, and the suggested statement can be reviewed before it runs.
"""

from __future__ import annotations

import secrets as _secrets

# Ambiguity-free alphabet: no I/O/l/0/1, so a generated password survives being
# read aloud or copied from a terminal.
_UPPER = "ABCDEFGHJKLMNPQRSTUVWXYZ"
_LOWER = "abcdefghijkmnopqrstuvwxyz"
_DIGITS = "23456789"
_SYMBOLS = "!@#$%&*?"


def generate_password(length: int = 20) -> str:
    """A random password using the CSPRNG, not the `random` module."""
    if length < 8:
        raise ValueError("length must be at least 8")
    alphabet = _UPPER + _LOWER + _DIGITS + _SYMBOLS
    chars = [
        _secrets.choice(_UPPER),
        _secrets.choice(_LOWER),
        _secrets.choice(_DIGITS),
        _secrets.choice(_SYMBOLS),
    ]
    chars += [_secrets.choice(alphabet) for _ in range(length - len(chars))]
    # SystemRandom.shuffle keeps the guaranteed-class characters unpredictable.
    _secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def add_index_statement(schema: str, table: str, columns: list[str]) -> str:
    cols = ", ".join(f"`{c}`" for c in columns)
    name = "idx_" + "_".join(c.lower() for c in columns)[:50]
    return (
        f"ALTER TABLE `{schema}`.`{table}`\n"
        f"  ADD INDEX `{name}` ({cols}),\n"
        f"  ALGORITHM=INPLACE, LOCK=NONE;"
    )


def create_readonly_user_statement(
    username: str, schema: str = "*", host: str = "%"
) -> tuple[str, str]:
    """Return (sql, password). The password is shown once and never stored."""
    password = generate_password()
    target = "*.*" if schema == "*" else f"`{schema}`.*"
    sql = f"""-- Create a read-only user for diagnostics.
CREATE USER '{username}'@'{host}' IDENTIFIED BY '{password}';

-- Reading data and schema:
GRANT SELECT, SHOW VIEW ON {target} TO '{username}'@'{host}';

-- Seeing other sessions' queries in the process list:
GRANT PROCESS ON *.* TO '{username}'@'{host}';

-- Reading replication status. MariaDB 10.5 split REPLICATION CLIENT in two and
-- kept the old name as an alias for the binary-log half only, so on 10.5+ the
-- SLAVE MONITOR line is the one that permits SHOW REPLICA STATUS. Run whichever
-- your server accepts -- the other raises a syntax error and is harmless:
GRANT REPLICATION CLIENT ON *.* TO '{username}'@'{host}';   -- MySQL, MariaDB < 10.5
GRANT SLAVE MONITOR ON *.* TO '{username}'@'{host}';        -- MariaDB >= 10.5

-- Slow-query digests and per-index read counts. Without this the server can
-- connect fine but slow_queries and index_report have no data source:
GRANT SELECT ON performance_schema.* TO '{username}'@'{host}';

-- Only needed when slow_query_log writes to a table rather than a file:
GRANT SELECT ON mysql.slow_log TO '{username}'@'{host}';

FLUSH PRIVILEGES;"""
    return sql, password


def kill_query_statement(thread_id: int, rds: bool = True) -> str:
    parts = [
        "-- Terminate the statement but keep the connection:",
        f"KILL QUERY {thread_id};",
        "",
        "-- Terminate the whole connection instead:",
        f"KILL CONNECTION {thread_id};",
    ]
    if rds:
        parts += [
            "",
            "-- On Amazon RDS the master user cannot use KILL directly; use the",
            "-- stored procedures instead:",
            f"CALL mysql.rds_kill_query({thread_id});",
            f"CALL mysql.rds_kill({thread_id});",
        ]
    return "\n".join(parts)


def grant_statement(username: str, schema: str, privileges: str, host: str = "%") -> str:
    target = "*.*" if schema == "*" else f"`{schema}`.*"
    return (
        f"GRANT {privileges} ON {target} TO '{username}'@'{host}';\n"
        f"FLUSH PRIVILEGES;\n\n"
        f"-- Verify with:\n"
        f"SHOW GRANTS FOR '{username}'@'{host}';"
    )


NEVER_EXECUTED = (
    "_This server is read-only and will not run the statement above. "
    "Review it, then apply it with your SQL client._"
)
