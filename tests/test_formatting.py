"""Output budgets: truncation must be visible, never silent."""

from __future__ import annotations

import datetime as dt
import decimal

import pytest

from rds_mcp.formatting import render


def test_empty_rows() -> None:
    assert render([]) == "_(0 rows)_"


def test_markdown_shape() -> None:
    out = render([{"a": 1, "b": 2}])
    lines = out.splitlines()
    assert lines[0] == "| a | b |"
    assert lines[1] == "| --- | --- |"
    assert lines[2] == "| 1 | 2 |"


def test_pipes_escaped_so_the_table_survives() -> None:
    assert "a\\|b" in render([{"c": "a|b"}])


def test_newlines_flattened() -> None:
    assert "\n" not in render([{"c": "a\nb"}]).splitlines()[2]


def test_row_truncation_is_reported() -> None:
    out = render([{"a": 1}], total_rows=500)
    assert "showing 1 of 500 rows" in out


def test_char_budget_is_reported() -> None:
    rows = [{"a": "x" * 500} for _ in range(100)]
    out = render(rows, char_budget=1000, cell_limit=500)
    assert "exceeded 1,000 characters" in out
    assert len(out) < 2000


def test_wide_cells_clipped() -> None:
    out = render([{"a": "y" * 1000}], cell_limit=50)
    assert "…" in out


def test_types_render_readably() -> None:
    out = render(
        [
            {
                "n": decimal.Decimal("1.50"),
                "d": dt.datetime(2026, 1, 2, 3, 4, 5),
                "z": None,
                "b": True,
            }
        ]
    )
    assert "1.50" in out and "2026-01-02" in out and "NULL" in out and "true" in out


def test_json_keeps_numbers_numeric() -> None:
    out = render([{"n": decimal.Decimal("1.5")}], fmt="json")
    assert '"n": 1.5' in out


def test_unknown_format_rejected() -> None:
    with pytest.raises(ValueError, match="unknown format"):
        render([{"a": 1}], fmt="csv")


def test_undecodable_bytes_become_hex() -> None:
    assert "0x" in render([{"b": b"\xff\xfe"}])
