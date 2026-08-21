"""Query execution tools: guarded ad-hoc SQL and plan inspection."""

from __future__ import annotations

import json
import re
from typing import Any

from rds_mcp import guard
from rds_mcp.connection import read_only_cursor
from rds_mcp.formatting import render
from rds_mcp.runtime import Runtime


def run_query(
    rt: Runtime,
    sql: str,
    profile: str | None = None,
    max_rows: int | None = None,
    fmt: str = "markdown",
) -> str:
    session = rt.session(profile)
    cap = max_rows or session.profile.limits.max_rows
    decision = guard.check(sql, max_rows=cap)

    with read_only_cursor(session.conn) as cur:
        cur.execute(decision.sql)
        rows = list(cur.fetchall() or [])

    header = [f"**profile:** `{session.profile.name}`  **rows:** {len(rows):,}"]
    if decision.notes:
        header.append("  \n".join(f"_note: {n}_" for n in decision.notes))
    if len(rows) == cap:
        header.append(
            f"_The row cap of {cap:,} was reached; there may be more matching rows._"
        )

    return "\n\n".join(["\n".join(header), render(rows, fmt=fmt)])


def explain_query(
    rt: Runtime,
    sql: str,
    profile: str | None = None,
    analyze: bool = False,
) -> str:
    """Show the optimiser's plan, flagging the patterns that cause slow queries."""
    session = rt.session(profile)

    # Reduce to one comment-free statement without judging it yet: a bare UPDATE
    # is rejected on its own, but is legitimate as the target of EXPLAIN.
    inner_sql, tokens = guard.normalize(sql)
    kind = tokens[0]

    if kind in ("EXPLAIN", "ANALYZE"):
        raise guard.GuardError(
            "pass the statement itself; this tool adds EXPLAIN for you"
        )

    verb = "ANALYZE" if analyze else "EXPLAIN"
    if analyze and kind not in ("SELECT", "WITH", "TABLE"):
        raise guard.GuardError(
            f"analyze=true runs the statement to collect real row counts, which is "
            f"only safe for SELECT. Use analyze=false to plan {kind} without "
            "executing it."
        )

    # A write statement is planned via its equivalent SELECT rather than by
    # sending EXPLAIN <dml> to the server. Two reasons, both fatal to the direct
    # approach: the server refuses to plan DML inside a read-only transaction,
    # and EXPLAIN UPDATE requires the UPDATE privilege, which a read-only user by
    # definition does not have. The equivalent SELECT has the same access path,
    # needs only SELECT, and keeps the read-only transaction intact.
    substituted = None
    if kind in _DML:
        inner_sql = _dml_to_select(inner_sql, kind)
        substituted = kind

    # The composed statement is what actually runs, so it is what gets checked.
    statement = guard.check(f"{verb} FORMAT=JSON {inner_sql}").sql

    with read_only_cursor(session.conn) as cur:
        cur.execute(statement)
        rows = list(cur.fetchall() or [])

    if not rows:
        return "_(the server returned no plan)_"

    raw = next(iter(rows[0].values()))
    try:
        plan = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return f"```\n{raw}\n```"

    findings = _plan_findings(plan)
    out = [f"**profile:** `{session.profile.name}`  **statement:** `{verb} FORMAT=JSON`"]
    if substituted:
        out.append(
            f"> **Planned as a SELECT.** The {substituted} was not sent to the server; "
            f"its filter was analysed as `{inner_sql}` instead. The access path — which "
            "index is used, and how many rows are examined to find the target rows — is "
            f"the same, which is what determines whether the {substituted} is slow. The "
            "write cost itself (index maintenance, undo, replication) is not shown."
        )
    if analyze:
        out.append("_note: ANALYZE executed the statement to gather real row counts._")
    if findings:
        out.append("### What stands out\n" + "\n".join(f"- {f}" for f in findings))
    else:
        out.append("### What stands out\n- Nothing obviously pathological in this plan.")
    out.append("### Full plan\n```json\n" + json.dumps(plan, indent=2, default=str) + "\n```")
    return "\n\n".join(out)


def _plan_findings(plan: Any) -> list[str]:
    """Walk the JSON plan for the handful of things that actually explain slowness."""
    findings: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return

        table = node.get("table_name") or node.get("table")
        access = node.get("access_type") or node.get("type")
        key = node.get("key")
        possible = node.get("possible_keys")
        rows = node.get("rows_examined_per_scan") or node.get("rows")

        if access == "ALL" and isinstance(table, str):
            detail = f"**Full table scan on `{table}`**"
            if rows:
                detail += f" — about {rows:,} rows examined" if isinstance(rows, int) else ""
            if possible:
                detail += f". Candidate indexes exist ({possible}) but none was chosen"
            else:
                detail += ". No usable index exists for this predicate"
            findings.append(detail + ".")
        elif access == "index" and isinstance(table, str):
            findings.append(f"Full index scan on `{table}` (key `{key}`).")

        if node.get("using_filesort"):
            findings.append("`Using filesort` — the sort cannot be served by an index.")
        if node.get("using_temporary_table"):
            findings.append("`Using temporary` — an intermediate table is materialised.")

        for value in node.values():
            walk(value)

    walk(plan)

    # The walk can revisit nested duplicates; keep first occurrences only.
    seen: set[str] = set()
    unique = []
    for item in findings:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


_DML = frozenset({"UPDATE", "DELETE", "INSERT", "REPLACE"})


class UnsupportedStatement(guard.GuardError):
    """The statement cannot be rewritten into an equivalent SELECT."""


def _dml_to_select(sql: str, kind: str) -> str:
    """Rewrite a single-table write into the SELECT with the same access path.

    Deliberately conservative: multi-table and joined forms are refused rather
    than guessed at, because a wrong rewrite would produce a plan for a
    different query and quietly mislead the investigation.
    """
    if kind in ("INSERT", "REPLACE"):
        select_at = _find_keyword(sql, "SELECT")
        if select_at is None:
            raise UnsupportedStatement(
                f"{kind} ... VALUES has no interesting plan: it inserts literal rows. "
                "If it is slow, the cost is index maintenance or lock waits, not a "
                "query plan — look at active_queries and blocking_locks."
            )
        return sql[select_at:]

    if kind == "UPDATE":
        set_at = _find_keyword(sql, "SET")
        if set_at is None:
            raise UnsupportedStatement("could not find the SET clause of this UPDATE")
        table = sql[len("UPDATE") : set_at].strip()
        tail_at = _find_keyword(sql, "WHERE")
        tail = sql[tail_at:] if tail_at is not None else ""
    else:  # DELETE
        from_at = _find_keyword(sql, "FROM")
        if from_at is None:
            raise UnsupportedStatement("could not find the FROM clause of this DELETE")
        where_at = _find_keyword(sql, "WHERE")
        end = where_at if where_at is not None else len(sql)
        table = sql[from_at + len("FROM") : end].strip()
        tail = sql[where_at:] if where_at is not None else ""

    table = _strip_modifiers(table)
    if not table or _looks_multi_table(table):
        raise UnsupportedStatement(
            f"this {kind} touches more than one table, which cannot be rewritten into "
            "a single equivalent SELECT without changing its meaning. Explain the "
            "SELECT you care about directly, or run EXPLAIN in a SQL client."
        )

    return f"SELECT * FROM {table} {tail}".strip()


def _strip_modifiers(table: str) -> str:
    for modifier in ("LOW_PRIORITY", "QUICK", "IGNORE"):
        table = re.sub(rf"^\s*{modifier}\s+", "", table, flags=re.I)
    return table.strip()


def _looks_multi_table(table: str) -> bool:
    return bool(re.search(r"\bJOIN\b|,|\bUSING\b", table, re.I))


def _find_keyword(sql: str, keyword: str) -> int | None:
    """Index of a keyword at parenthesis depth 0, outside quotes.

    Depth matters: a subquery in a SET clause can contain its own WHERE, and
    matching that one would slice the statement in the wrong place.
    """
    depth = 0
    i = 0
    n = len(sql)
    target = keyword.upper()
    while i < n:
        ch = sql[i]
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            while i < n:
                if sql[i] == "\\" and quote != "`":
                    i += 2
                    continue
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        i += 2
                        continue
                    break
                i += 1
            i += 1
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0 and (ch.isalpha() or ch == "_"):
            j = i
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            if sql[i:j].upper() == target:
                return i
            i = j
            continue
        i += 1
    return None
