"""Render result rows into something compact enough to sit in a model's context.

Two budgets apply: a row cap (so a runaway query cannot flood the transcript)
and a character budget (so a small number of very wide rows cannot either).
Whenever either bites, the output says so explicitly rather than silently
returning a partial answer.
"""

from __future__ import annotations

import datetime as dt
import decimal
import json
from typing import Any

CHAR_BUDGET = 40_000
CELL_LIMIT = 400


def render(
    rows: list[dict[str, Any]],
    *,
    total_rows: int | None = None,
    fmt: str = "markdown",
    char_budget: int = CHAR_BUDGET,
    cell_limit: int = CELL_LIMIT,
) -> str:
    """Format rows as a markdown table or JSON, applying the character budget."""
    if fmt not in ("markdown", "json"):
        raise ValueError(f"unknown format {fmt!r}; expected 'markdown' or 'json'")

    if not rows:
        return "_(0 rows)_"

    shown = total_rows if total_rows is not None else len(rows)

    if fmt == "json":
        body = json.dumps(
            [{k: _scalar(v) for k, v in row.items()} for row in rows],
            indent=2,
            default=str,
        )
        return _apply_budget(body, len(rows), shown, char_budget)

    columns = list(rows[0].keys())
    lines = [
        "| " + " | ".join(columns) + " |",
        "| " + " | ".join("---" for _ in columns) + " |",
    ]
    for row in rows:
        lines.append(
            "| " + " | ".join(_cell(row.get(c), cell_limit) for c in columns) + " |"
        )

    body = "\n".join(lines)
    return _apply_budget(body, len(rows), shown, char_budget)


def _apply_budget(body: str, rendered: int, total: int, char_budget: int) -> str:
    footer = ""
    if rendered < total:
        footer = f"\n\n_[truncated: showing {rendered:,} of {total:,} rows]_"

    if len(body) > char_budget:
        body = body[:char_budget]
        # Drop the final, probably-mangled line.
        body = body.rsplit("\n", 1)[0]
        footer = (
            f"\n\n_[truncated: output exceeded {char_budget:,} characters. "
            "Narrow the column list or add a tighter WHERE clause.]_"
        )

    return body + footer


def _cell(value: Any, limit: int) -> str:
    text = _stringify(value)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    # Pipes and newlines would break the table structure.
    return text.replace("|", "\\|").replace("\n", " ").replace("\r", "")


def _stringify(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return f"0x{value.hex()[:64]}"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dt.datetime, dt.date, dt.time, dt.timedelta)):
        return str(value)
    if isinstance(value, decimal.Decimal):
        return format(value, "f")
    return str(value)


def _scalar(value: Any) -> Any:
    """JSON-safe conversion that keeps numbers as numbers."""
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return f"0x{value.hex()[:64]}"
    if isinstance(value, (dt.datetime, dt.date, dt.time, dt.timedelta)):
        return str(value)
    return value
