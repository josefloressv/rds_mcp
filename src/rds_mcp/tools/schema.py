"""Schema introspection: databases, tables, views, columns, and index checks."""

from __future__ import annotations

from typing import Any

from rds_mcp.connection import read_only_cursor, run
from rds_mcp.formatting import render
from rds_mcp.runtime import Runtime, Session

_SYSTEM_SCHEMAS = ("information_schema", "performance_schema", "mysql", "sys")


def list_databases(rt: Runtime, profile: str | None = None) -> str:
    session = rt.session(profile)
    rows, _ = run(
        session.conn,
        """
        SELECT s.SCHEMA_NAME AS `database`,
               COUNT(t.TABLE_NAME) AS objects,
               COALESCE(ROUND(SUM(t.DATA_LENGTH + t.INDEX_LENGTH) / 1024 / 1024, 1), 0)
                   AS size_mb
        FROM information_schema.SCHEMATA s
        LEFT JOIN information_schema.TABLES t ON t.TABLE_SCHEMA = s.SCHEMA_NAME
        WHERE s.SCHEMA_NAME NOT IN %s
        GROUP BY s.SCHEMA_NAME
        ORDER BY size_mb DESC
        """,
        (_SYSTEM_SCHEMAS,),
    )
    return f"**profile:** `{session.profile.name}`\n\n" + render(rows)


def list_tables(
    rt: Runtime,
    database: str | None = None,
    pattern: str | None = None,
    profile: str | None = None,
) -> str:
    session = rt.session(profile)
    schema = _schema(session, database)

    sql = """
        SELECT TABLE_NAME AS name,
               TABLE_TYPE AS type,
               ENGINE AS engine,
               TABLE_ROWS AS est_rows,
               ROUND(DATA_LENGTH / 1024 / 1024, 1) AS data_mb,
               ROUND(INDEX_LENGTH / 1024 / 1024, 1) AS index_mb
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = %s
    """
    args: list[Any] = [schema]
    if pattern:
        sql += " AND TABLE_NAME LIKE %s"
        args.append(pattern)
    sql += " ORDER BY DATA_LENGTH DESC"

    rows, _ = run(session.conn, sql, tuple(args))
    views = sum(1 for r in rows if r.get("type") == "VIEW")
    header = f"**profile:** `{session.profile.name}`  **database:** `{schema}`"
    if views:
        header += (
            f"\n\n_{views} of these are views, not base tables — `est_rows` is "
            "meaningless for them._"
        )
    return header + "\n\n" + render(rows)


def describe_table(
    rt: Runtime, table: str, database: str | None = None, profile: str | None = None
) -> str:
    """Full description of a table, or of a view including its algorithm."""
    session = rt.session(profile)
    schema = _schema(session, database)

    kind_rows, _ = run(
        session.conn,
        "SELECT TABLE_TYPE FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
        (schema, table),
    )
    if not kind_rows:
        return f"No table or view named `{table}` in `{schema}`."

    if kind_rows[0]["TABLE_TYPE"] == "VIEW":
        return _describe_view(session, schema, table)
    return _describe_table(session, schema, table)


def _describe_table(session: Session, schema: str, table: str) -> str:
    columns, _ = run(
        session.conn,
        """
        SELECT COLUMN_NAME AS column_name, COLUMN_TYPE AS type,
               IS_NULLABLE AS nullable, COLUMN_KEY AS `key`,
               COLUMN_DEFAULT AS `default`, EXTRA AS extra
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
        ORDER BY ORDINAL_POSITION
        """,
        (schema, table),
    )
    indexes, _ = run(
        session.conn,
        """
        SELECT INDEX_NAME AS index_name,
               GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX) AS columns,
               IF(NON_UNIQUE = 0, 'yes', 'no') AS unique_index,
               INDEX_TYPE AS type,
               MAX(CARDINALITY) AS cardinality
        FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
        GROUP BY INDEX_NAME, NON_UNIQUE, INDEX_TYPE
        ORDER BY IF(INDEX_NAME = 'PRIMARY', 0, 1), INDEX_NAME
        """,
        (schema, table),
    )
    foreign_keys, _ = run(
        session.conn,
        """
        SELECT CONSTRAINT_NAME AS name, COLUMN_NAME AS `column`,
               REFERENCED_TABLE_NAME AS references_table,
               REFERENCED_COLUMN_NAME AS references_column
        FROM information_schema.KEY_COLUMN_USAGE
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
          AND REFERENCED_TABLE_NAME IS NOT NULL
        ORDER BY CONSTRAINT_NAME, ORDINAL_POSITION
        """,
        (schema, table),
    )

    parts = [
        f"# `{schema}`.`{table}` (base table)",
        "## Columns\n" + render(columns),
        "## Indexes\n" + render(indexes),
    ]
    if foreign_keys:
        parts.append("## Foreign keys\n" + render(foreign_keys))

    ddl = _show_create(session, "TABLE", schema, table)
    if ddl:
        parts.append("## DDL\n```sql\n" + ddl + "\n```")
    return "\n\n".join(parts)


def _describe_view(session: Session, schema: str, view: str) -> str:
    meta, _ = run(
        session.conn,
        """
        SELECT VIEW_DEFINITION AS definition, CHECK_OPTION AS check_option,
               IS_UPDATABLE AS is_updatable, DEFINER AS definer,
               SECURITY_TYPE AS security_type
        FROM information_schema.VIEWS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
        """,
        (schema, view),
    )
    columns, _ = run(
        session.conn,
        """
        SELECT COLUMN_NAME AS column_name, COLUMN_TYPE AS type, IS_NULLABLE AS nullable
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
        ORDER BY ORDINAL_POSITION
        """,
        (schema, view),
    )

    ddl = _show_create(session, "VIEW", schema, view) or ""
    algorithm = _view_algorithm(ddl)

    parts = [f"# `{schema}`.`{view}` (view)"]

    note = _algorithm_note(algorithm)
    parts.append(f"**Algorithm:** `{algorithm}`\n\n{note}")

    if meta:
        row = meta[0]
        parts.append(
            f"**Updatable:** {row.get('is_updatable')}  "
            f"**Security:** {row.get('security_type')}"
        )

    base_tables = _view_base_tables(session, schema, view, ddl)
    if base_tables:
        parts.append(
            "## Underlying tables\n"
            + "\n".join(f"- `{t}`" for t in base_tables)
            + "\n\nUse `describe_table` and `index_check` on these to find the real cost."
        )

    parts.append("## Columns\n" + render(columns))
    if ddl:
        parts.append("## DDL\n```sql\n" + ddl + "\n```")
    return "\n\n".join(parts)


def _view_algorithm(ddl: str) -> str:
    upper = ddl.upper()
    for candidate in ("MERGE", "TEMPTABLE", "UNDEFINED"):
        if f"ALGORITHM={candidate}" in upper.replace(" ", ""):
            return candidate
    return "UNDEFINED"


def _algorithm_note(algorithm: str) -> str:
    if algorithm == "TEMPTABLE":
        return (
            "**A TEMPTABLE view is materialised before the outer query runs.** Indexes "
            "on the underlying tables cannot be used to satisfy the outer WHERE or a "
            "COUNT(*), so it is slow in proportion to the whole view, not to the rows "
            "you asked for. This is a frequent cause of a query that times out while "
            "the server looks idle."
        )
    if algorithm == "MERGE":
        return (
            "A MERGE view is inlined into the outer query, so the underlying tables' "
            "indexes remain usable."
        )
    return (
        "UNDEFINED lets the optimiser choose; it usually picks MERGE, but falls back to "
        "TEMPTABLE when the definition uses aggregation, DISTINCT, UNION, GROUP BY, or a "
        "subquery in the select list — in which case the TEMPTABLE caveat applies."
    )


def _view_base_tables(
    session: Session, schema: str, view: str, ddl: str
) -> list[str]:
    """MySQL 8 exposes VIEW_TABLE_USAGE; MariaDB has no equivalent."""
    if session.caps.view_table_usage:
        rows, _ = run(
            session.conn,
            """
            SELECT DISTINCT CONCAT(TABLE_SCHEMA, '.', TABLE_NAME) AS t
            FROM information_schema.VIEW_TABLE_USAGE
            WHERE VIEW_SCHEMA = %s AND VIEW_NAME = %s
            """,
            (schema, view),
        )
        if rows:
            return [r["t"] for r in rows]

    # Fall back to reading the definition. Deliberately conservative: only
    # names that resolve to a real table in this schema are reported.
    import re

    # The server rewrites joins with parentheses when it stores the definition
    # (``from (`a` `x` left join `b` `y` on ...)``), so the name is not always the
    # next token after FROM/JOIN — allow the punctuation in between.
    candidates = {
        m.group(1).strip("`")
        for m in re.finditer(r"\b(?:FROM|JOIN)\b[\s(]+`?([A-Za-z0-9_$]+)`?", ddl, re.I)
    }
    if not candidates:
        return []
    rows, _ = run(
        session.conn,
        "SELECT TABLE_NAME AS t FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME IN %s",
        (schema, tuple(candidates)),
    )
    return sorted(f"{schema}.{r['t']}" for r in rows)


def index_check(
    rt: Runtime,
    table: str,
    columns: list[str],
    database: str | None = None,
    profile: str | None = None,
) -> str:
    """Answer directly: is there an index that can serve a lookup on these columns?"""
    session = rt.session(profile)
    schema = _schema(session, database)
    wanted = [c.strip().strip("`") for c in columns if c.strip()]
    if not wanted:
        return "No columns given to check."

    rows, _ = run(
        session.conn,
        """
        SELECT INDEX_NAME AS index_name, SEQ_IN_INDEX AS position,
               COLUMN_NAME AS column_name, NON_UNIQUE AS non_unique,
               CARDINALITY AS cardinality
        FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
        ORDER BY INDEX_NAME, SEQ_IN_INDEX
        """,
        (schema, table),
    )
    if not rows:
        exists, _ = run(
            session.conn,
            "SELECT 1 AS x FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
            (schema, table),
        )
        if not exists:
            return f"No table named `{table}` in `{schema}`."
        return (
            f"`{schema}`.`{table}` has **no indexes at all**, so any lookup on "
            f"{_fmt_cols(wanted)} is a full table scan."
        )

    indexes: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        indexes.setdefault(row["index_name"], []).append(row)

    exact: list[str] = []
    prefix: list[str] = []
    non_leading: list[str] = []

    for name, entries in indexes.items():
        ordered = [e["column_name"] for e in sorted(entries, key=lambda e: e["position"])]
        leading = ordered[: len(wanted)]
        if leading == wanted:
            (exact if len(ordered) == len(wanted) else prefix).append(
                f"`{name}` ({', '.join(ordered)})"
            )
        elif ordered[0] == wanted[0]:
            prefix.append(f"`{name}` ({', '.join(ordered)}) — leading column only")
        elif any(c in ordered for c in wanted):
            position = ordered.index(next(c for c in wanted if c in ordered)) + 1
            non_leading.append(
                f"`{name}` ({', '.join(ordered)}) — at position {position}, not leading"
            )

    parts = [f"# Index check: `{schema}`.`{table}` on {_fmt_cols(wanted)}"]

    if exact or prefix:
        parts.append("**Verdict: yes** — a usable index exists.")
        for item in exact + prefix:
            parts.append(f"- {item}")
    elif non_leading:
        parts.append(
            "**Verdict: partial** — the column appears in an index, but not as the "
            "leading column, so an equality lookup on it cannot use that index. "
            "A B-tree index is only usable from its leftmost column onwards."
        )
        for item in non_leading:
            parts.append(f"- {item}")
    else:
        parts.append(
            f"**Verdict: no** — nothing indexes {_fmt_cols(wanted)}, so a query "
            "filtering on it must scan the whole table."
        )

    if not exact and not prefix:
        from rds_mcp.tools.advise import add_index_statement

        parts.append(
            "## Suggested fix\n"
            "```sql\n" + add_index_statement(schema, table, wanted) + "\n```\n"
            "_This server will not run it. Apply it with a SQL client, ideally after "
            "confirming the plan with `explain_query`._"
        )

    parts.append(
        "## All indexes on this table\n"
        + render(
            [
                {
                    "index": name,
                    "columns": ", ".join(
                        e["column_name"] for e in sorted(entries, key=lambda e: e["position"])
                    ),
                    "unique": "no" if entries[0]["non_unique"] else "yes",
                    "cardinality": max(
                        (e["cardinality"] or 0) for e in entries
                    ),
                }
                for name, entries in indexes.items()
            ]
        )
    )
    return "\n\n".join(parts)


def _fmt_cols(columns: list[str]) -> str:
    return ", ".join(f"`{c}`" for c in columns)


def _schema(session: Session, database: str | None) -> str:
    schema = database or session.profile.database
    if not schema:
        raise ValueError(
            "no database given and the profile does not set one; pass 'database'"
        )
    return schema


def _show_create(session: Session, kind: str, schema: str, name: str) -> str | None:
    with read_only_cursor(session.conn) as cur:
        try:
            cur.execute(f"SHOW CREATE {kind} `{schema}`.`{name}`")
            row = cur.fetchone()
        except Exception:
            return None
    if not row:
        return None
    values = list(row.values())
    return str(values[1]) if len(values) > 1 else None
