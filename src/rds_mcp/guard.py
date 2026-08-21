"""Read-only SQL statement gate.

This is layer 1 of the defence-in-depth described in the README. It is *not* the
security boundary — a read-only database user is. The guard exists to turn
mistakes into clear errors before they reach the server, and to make the
server's intent auditable.

Rules, in order:

1. Comments are stripped; MySQL executable comments (``/*! ... */``) are
   rejected outright, since their contents run despite looking inert.
2. Exactly one statement may be present.
3. The leading keyword must be in the allowlist.
4. ``EXPLAIN``- and ``ANALYZE``-prefixed DML are both rejected, for different
   reasons. ``ANALYZE UPDATE`` genuinely executes the statement in MariaDB.
   ``EXPLAIN UPDATE`` does not, but the server refuses to plan DML inside a
   read-only transaction and requires the write privilege regardless — so it
   cannot work for the read-only user this server is meant to run as. To plan a
   slow write, ``tools.query.explain_query`` rewrites it into the SELECT with
   the same access path.
5. A set of dangerous constructs is rejected anywhere in the text.
6. A bare ``SELECT`` without ``LIMIT`` gets one appended.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import sqlparse

# Statements that only ever read.
_ALLOWED_LEADING = frozenset(
    {"SELECT", "WITH", "SHOW", "EXPLAIN", "DESCRIBE", "DESC", "ANALYZE", "TABLE", "VALUES"}
)

# Statements that mutate. Always rejected here; explain_query rewrites them into
# the equivalent SELECT before asking the guard to approve anything.
_DML_KEYWORDS = frozenset({"UPDATE", "DELETE", "INSERT", "REPLACE"})

# Constructs that read-only statements have no business containing. Each entry is
# (compiled pattern, human explanation).
_BLOCKED: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bINTO\s+(OUTFILE|DUMPFILE)\b", re.I), "writes to the server filesystem"),
    (re.compile(r"\bLOAD\s+DATA\b", re.I), "reads server files into a table"),
    (re.compile(r"\bLOAD_FILE\s*\(", re.I), "reads server files"),
    (re.compile(r"\bFOR\s+UPDATE\b", re.I), "takes write locks"),
    (re.compile(r"\bLOCK\s+IN\s+SHARE\s+MODE\b", re.I), "takes locks"),
    (re.compile(r"\bFOR\s+SHARE\b", re.I), "takes locks"),
    (re.compile(r"\bGET_LOCK\s*\(", re.I), "takes a named lock"),
    (re.compile(r"\bRELEASE_LOCK\s*\(", re.I), "mutates lock state"),
    (re.compile(r"\bSLEEP\s*\(", re.I), "can hold a connection open indefinitely"),
    (re.compile(r"\bBENCHMARK\s*\(", re.I), "can consume unbounded CPU"),
    (re.compile(r"\bSET\s+GLOBAL\b", re.I), "changes server configuration"),
    (re.compile(r"\bSET\s+PERSIST", re.I), "changes server configuration"),
    (re.compile(r"\bHANDLER\b", re.I), "bypasses the normal read path"),
    (re.compile(r"\bsys_exec\s*\(", re.I), "executes shell commands"),
    (re.compile(r"\bsys_eval\s*\(", re.I), "executes shell commands"),
]

# `/*!40001 SELECT ... */` — contents execute on matching server versions.
_EXECUTABLE_COMMENT = re.compile(r"/\*!\d*")

_HAS_LIMIT = re.compile(r"\bLIMIT\s+\d+", re.I)
# Statement forms where appending LIMIT is invalid or pointless.
_NO_LIMIT_FORMS = ("SHOW", "EXPLAIN", "DESCRIBE", "DESC", "ANALYZE")


class GuardError(Exception):
    """Raised when a statement is not provably read-only."""


@dataclass
class GuardDecision:
    """The guard's verdict plus a record of what it changed."""

    sql: str
    leading_keyword: str
    limit_applied: int | None = None
    notes: list[str] = field(default_factory=list)


def check(sql: str, *, max_rows: int | None = None) -> GuardDecision:
    """Validate a statement is read-only, returning the SQL to actually run.

    Raises GuardError with an explanation of which rule rejected it.
    """
    if not sql or not sql.strip():
        raise GuardError("empty statement")

    single, tokens = normalize(sql)

    leading = tokens[0]
    notes: list[str] = []

    if leading in _DML_KEYWORDS:
        raise GuardError(
            f"{leading} modifies data and is never executed by this server. "
            "To see why it is slow, pass it to the explain_query tool, which "
            "analyses the equivalent SELECT. To run it, use a SQL client."
        )

    if leading not in _ALLOWED_LEADING:
        raise GuardError(
            f"{leading} is not a read-only statement. Allowed: "
            + ", ".join(sorted(_ALLOWED_LEADING))
        )

    second = tokens[1] if len(tokens) > 1 else None

    if leading == "WITH":
        # A CTE prelude can front any DML: `WITH x AS (SELECT 1) DELETE FROM t`.
        # Only the statement *after* the CTE list decides what this does.
        body = _top_level_statement_kind(single)
        if body in _DML_KEYWORDS:
            raise GuardError(
                f"the CTE prelude is followed by {body}, which modifies data. "
                "Only 'WITH ... SELECT' is accepted."
            )
        if body != "SELECT":
            raise GuardError(
                "could not confirm the CTE resolves to a SELECT; rejected as unverifiable"
            )

    if leading == "EXPLAIN" and second == "ANALYZE":
        # MySQL's EXPLAIN ANALYZE runs the statement, so it inherits ANALYZE's rules.
        target = _analyze_target(tokens[1:])
        if target in _DML_KEYWORDS:
            raise GuardError(
                f"EXPLAIN ANALYZE {target} executes the statement. "
                f"Use plain EXPLAIN {target} to see the plan without running it."
            )
        notes.append("EXPLAIN ANALYZE executes the SELECT to gather real row counts")

    if leading == "ANALYZE":
        # MariaDB's ANALYZE <stmt> executes the statement to collect real row
        # counts. That is acceptable for SELECT and never for DML. ANALYZE TABLE
        # rewrites index statistics, so it is rejected too.
        target = _analyze_target(tokens)
        if target in _DML_KEYWORDS:
            raise GuardError(
                f"ANALYZE {target} actually executes the statement in MariaDB, "
                f"unlike EXPLAIN {target}. Use EXPLAIN instead."
            )
        if target != "SELECT":
            raise GuardError(
                "only 'ANALYZE [FORMAT=JSON] SELECT ...' is allowed; "
                "ANALYZE TABLE rewrites index statistics"
            )
        notes.append("ANALYZE executes the SELECT to gather real row counts")

    if leading == "EXPLAIN" and second in _DML_KEYWORDS:
        # Safe in itself — EXPLAIN does not execute — but the server refuses to
        # plan DML inside a read-only transaction, and doing so requires the
        # write privilege a read-only user lacks. explain_query rewrites the
        # statement into its equivalent SELECT instead, which needs neither.
        raise GuardError(
            f"the server will not plan a {second} inside a read-only transaction, "
            f"and EXPLAIN {second} requires the {second} privilege in any case. "
            "Use the explain_query tool with the statement itself: it analyses the "
            "equivalent SELECT, which has the same access path."
        )

    for pattern, reason in _BLOCKED:
        if pattern.search(single):
            raise GuardError(
                f"statement contains {pattern.pattern.strip()} which {reason}; rejected"
            )

    limit_applied: int | None = None
    if max_rows is not None and _should_add_limit(leading, single):
        single = f"{single}\nLIMIT {max_rows}"
        limit_applied = max_rows
        notes.append(f"no LIMIT present; appended LIMIT {max_rows}")

    return GuardDecision(
        sql=single, leading_keyword=leading, limit_applied=limit_applied, notes=notes
    )


def normalize(sql: str) -> tuple[str, list[str]]:
    """Reduce input to a single comment-free statement plus its word tokens.

    Split out from `check` so a caller can safely compose a prefix (such as
    EXPLAIN) around verified single-statement text and then run the full check
    on the result, rather than checking the fragment under the wrong rules.
    """
    if _EXECUTABLE_COMMENT.search(sql):
        raise GuardError(
            "statement contains a MySQL executable comment (/*! ... */), whose "
            "contents run on matching server versions; rejected as unverifiable"
        )

    # Strip comments before counting statements so `-- ;` cannot confuse the split.
    stripped = sqlparse.format(sql, strip_comments=True).strip()
    if not stripped:
        raise GuardError("statement contains only comments")

    statements = [s for s in sqlparse.split(stripped) if s.strip()]
    if len(statements) > 1:
        raise GuardError(
            f"expected a single statement, found {len(statements)}; "
            "multi-statement input is never accepted"
        )

    single = statements[0].strip().rstrip(";").strip()
    if not single:
        raise GuardError("empty statement")

    tokens = _keywords(single)
    if not tokens:
        raise GuardError("could not identify a leading keyword")

    return single, tokens


def _keywords(sql: str) -> list[str]:
    """Uppercased word tokens, used for prefix inspection."""
    return [m.group(0).upper() for m in re.finditer(r"[A-Za-z_]+", sql)]


def _analyze_target(tokens: list[str]) -> str | None:
    """The statement kind an ANALYZE applies to, skipping FORMAT=JSON."""
    for token in tokens[1:]:
        if token in ("FORMAT", "JSON", "TRADITIONAL"):
            continue
        return token
    return None


def _should_add_limit(leading: str, sql: str) -> bool:
    if leading in _NO_LIMIT_FORMS:
        return False
    if _HAS_LIMIT.search(sql):
        return False
    # A trailing INTO/UNION-with-limit edge case is rare enough that appending is
    # still valid SQL; sqlparse cannot cheaply tell us otherwise.
    return True


def _top_level_statement_kind(sql: str) -> str | None:
    """The statement kind at parenthesis depth 0, ignoring CTE bodies.

    Used to see past a `WITH` prelude: the CTE definitions live inside
    parentheses, so the first depth-0 statement keyword after them is what the
    statement actually does. String literals and quoted identifiers are skipped
    so that a column named "delete" cannot trigger a false positive.
    """
    kinds = _DML_KEYWORDS | {"SELECT"}
    depth = 0
    i = 0
    n = len(sql)
    word = []

    def flush() -> str | None:
        if not word:
            return None
        token = "".join(word).upper()
        word.clear()
        return token if depth == 0 and token in kinds else None

    while i < n:
        ch = sql[i]
        if ch in ("'", '"', "`"):
            found = flush()
            if found:
                return found
            quote = ch
            i += 1
            while i < n:
                if sql[i] == "\\" and quote != "`":
                    i += 2
                    continue
                if sql[i] == quote:
                    # Doubled quote is an escaped quote, not a terminator.
                    if i + 1 < n and sql[i + 1] == quote:
                        i += 2
                        continue
                    break
                i += 1
            i += 1
            continue
        if ch.isalnum() or ch == "_":
            word.append(ch)
            i += 1
            continue
        found = flush()
        if found:
            return found
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        i += 1

    return flush()
