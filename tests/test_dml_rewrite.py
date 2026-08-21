"""Rewriting a write statement into the SELECT with the same access path.

A wrong rewrite would produce a plan for a different query and quietly mislead
an investigation, so the unsupported cases must refuse rather than guess.
"""

from __future__ import annotations

import pytest

from rds_mcp.tools.query import UnsupportedStatement, _dml_to_select, _find_keyword


class TestUpdate:
    def test_simple(self) -> None:
        assert (
            _dml_to_select("UPDATE team SET a = 1 WHERE b = 2", "UPDATE")
            == "SELECT * FROM team WHERE b = 2"
        )

    def test_keeps_order_and_limit(self) -> None:
        out = _dml_to_select(
            "UPDATE team SET a = 1 WHERE b = 2 ORDER BY id LIMIT 5", "UPDATE"
        )
        assert out == "SELECT * FROM team WHERE b = 2 ORDER BY id LIMIT 5"

    def test_subquery_where_is_not_mistaken_for_the_outer_one(self) -> None:
        out = _dml_to_select(
            "UPDATE team SET n = (SELECT n FROM staff WHERE id = 3) WHERE id = 9",
            "UPDATE",
        )
        assert out == "SELECT * FROM team WHERE id = 9"

    def test_without_where(self) -> None:
        assert _dml_to_select("UPDATE team SET a = 1", "UPDATE") == "SELECT * FROM team"

    def test_modifiers_stripped(self) -> None:
        out = _dml_to_select("UPDATE IGNORE team SET a = 1 WHERE b = 2", "UPDATE")
        assert out == "SELECT * FROM team WHERE b = 2"

    def test_multi_table_refused(self) -> None:
        with pytest.raises(UnsupportedStatement, match="more than one table"):
            _dml_to_select(
                "UPDATE team t JOIN staff s ON s.id = t.staff_id SET t.a = 1", "UPDATE"
            )

    def test_comma_join_refused(self) -> None:
        with pytest.raises(UnsupportedStatement, match="more than one table"):
            _dml_to_select("UPDATE team, staff SET team.a = 1", "UPDATE")


class TestDelete:
    def test_simple(self) -> None:
        assert (
            _dml_to_select("DELETE FROM team WHERE b = 2", "DELETE")
            == "SELECT * FROM team WHERE b = 2"
        )

    def test_without_where(self) -> None:
        assert _dml_to_select("DELETE FROM team", "DELETE") == "SELECT * FROM team"

    def test_using_refused(self) -> None:
        with pytest.raises(UnsupportedStatement, match="more than one table"):
            _dml_to_select("DELETE FROM team USING team, staff", "DELETE")


class TestInsert:
    def test_insert_select_keeps_the_select(self) -> None:
        out = _dml_to_select("INSERT INTO t (a) SELECT a FROM team WHERE x = 1", "INSERT")
        assert out == "SELECT a FROM team WHERE x = 1"

    def test_insert_values_has_no_plan(self) -> None:
        with pytest.raises(UnsupportedStatement, match="no interesting plan"):
            _dml_to_select("INSERT INTO t (a) VALUES (1)", "INSERT")


class TestFindKeyword:
    def test_ignores_keyword_inside_parens(self) -> None:
        sql = "UPDATE t SET a = (SELECT 1 FROM x WHERE y = 2) WHERE z = 3"
        assert sql[_find_keyword(sql, "WHERE") :] == "WHERE z = 3"

    def test_ignores_keyword_inside_a_string(self) -> None:
        sql = "UPDATE t SET a = 'where is it' WHERE z = 3"
        assert sql[_find_keyword(sql, "WHERE") :] == "WHERE z = 3"

    def test_ignores_substring_matches(self) -> None:
        # "wherever" must not match "WHERE".
        sql = "UPDATE t SET wherever = 1 WHERE z = 3"
        assert sql[_find_keyword(sql, "WHERE") :] == "WHERE z = 3"

    def test_absent_keyword(self) -> None:
        assert _find_keyword("SELECT 1", "WHERE") is None
