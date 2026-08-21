"""Table-driven tests for the read-only statement gate.

The guard is the one component where a false negative means a write reaches a
production database, so the corpus is deliberately adversarial.
"""

from __future__ import annotations

import pytest

from rds_mcp.guard import GuardError, check

ALLOWED = [
    "SELECT 1",
    "select id, name from users where id = 5",
    "SELECT * FROM t LIMIT 10",
    "WITH recent AS (SELECT * FROM orders WHERE created_at > NOW() - INTERVAL 1 DAY) "
    "SELECT COUNT(*) FROM recent",
    "SHOW FULL PROCESSLIST",
    "SHOW GLOBAL STATUS LIKE 'Threads%'",
    "SHOW CREATE TABLE accounts",
    "SHOW INDEX FROM team",
    "DESCRIBE accounts",
    "DESC accounts",
    "EXPLAIN SELECT * FROM t WHERE x = 1",
    "EXPLAIN FORMAT=JSON SELECT * FROM t",
    "ANALYZE FORMAT=JSON SELECT * FROM t",
    "SELECT * FROM t -- trailing comment",
    "SELECT * FROM t /* inline */ WHERE id = 1",
    "SELECT * FROM t;",
    "TABLE t",
]

# EXPLAIN does not execute DML, but the server refuses to plan it inside a
# read-only transaction and requires the write privilege anyway. The guard
# rejects it with a pointer to explain_query, which rewrites to a SELECT.
REJECTED_EXPLAIN_DML = [
    "EXPLAIN UPDATE team SET name = 'x' WHERE id = 1",
    "EXPLAIN DELETE FROM team WHERE id = 1",
    "EXPLAIN INSERT INTO team (name) VALUES ('x')",
    "explain update team set marked_for_drop = 1 where staff_id = 7",
]

REJECTED = [
    # Bare DML
    "UPDATE t SET c = 1",
    "DELETE FROM t",
    "INSERT INTO t VALUES (1)",
    "REPLACE INTO t VALUES (1)",
    "TRUNCATE TABLE t",
    "DROP TABLE t",
    "CREATE TABLE t (id INT)",
    "ALTER TABLE t ADD COLUMN c INT",
    "GRANT SELECT ON *.* TO 'x'@'%'",
    "CREATE USER 'x'@'%' IDENTIFIED BY 'y'",
    "KILL 12345",
    "FLUSH TABLES",
    "CALL some_proc()",
    # Multi-statement
    "SELECT 1; DROP TABLE t",
    "SELECT 1;DELETE FROM t",
    "SELECT 1; -- c\nUPDATE t SET c=1",
    # Executable comments
    "/*!32302 DROP TABLE t */",
    "SELECT 1 /*!40001 , (SELECT 1) */",
    # CTE fronting DML
    "WITH x AS (SELECT 1) DELETE FROM t",
    "WITH x AS (SELECT 1) UPDATE t SET c = 1",
    "WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x",
    # Filesystem and lock escapes
    "SELECT * FROM t INTO OUTFILE '/tmp/x'",
    "SELECT * FROM t INTO DUMPFILE '/tmp/x'",
    "SELECT LOAD_FILE('/etc/passwd')",
    "LOAD DATA INFILE '/tmp/x' INTO TABLE t",
    "SELECT * FROM t FOR UPDATE",
    "SELECT * FROM t LOCK IN SHARE MODE",
    "SELECT GET_LOCK('x', 10)",
    "SELECT SLEEP(100)",
    "SELECT BENCHMARK(1000000, MD5('x'))",
    "SET GLOBAL max_connections = 1000",
    "HANDLER t OPEN",
    # ANALYZE executes in MariaDB
    "ANALYZE UPDATE t SET c = 1",
    "ANALYZE DELETE FROM t",
    "ANALYZE TABLE t",
    "EXPLAIN ANALYZE UPDATE t SET c = 1",
    "EXPLAIN ANALYZE DELETE FROM t",
    # Degenerate
    "",
    "   ",
    "-- just a comment",
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_allowed(sql: str) -> None:
    decision = check(sql)
    assert decision.sql


@pytest.mark.parametrize("sql", REJECTED_EXPLAIN_DML)
def test_explain_dml_points_at_explain_query(sql: str) -> None:
    with pytest.raises(GuardError, match="explain_query"):
        check(sql)


@pytest.mark.parametrize("sql", REJECTED)
def test_rejected(sql: str) -> None:
    with pytest.raises(GuardError):
        check(sql)


def test_limit_appended_when_absent() -> None:
    decision = check("SELECT * FROM t", max_rows=200)
    assert decision.limit_applied == 200
    assert decision.sql.rstrip().endswith("LIMIT 200")
    assert any("appended LIMIT 200" in n for n in decision.notes)


def test_existing_limit_respected() -> None:
    decision = check("SELECT * FROM t LIMIT 5", max_rows=200)
    assert decision.limit_applied is None
    assert "LIMIT 200" not in decision.sql


def test_no_limit_appended_to_show() -> None:
    decision = check("SHOW FULL PROCESSLIST", max_rows=200)
    assert decision.limit_applied is None


def test_trailing_semicolon_stripped() -> None:
    assert not check("SELECT 1;").sql.endswith(";")


def test_quoted_identifier_named_delete_is_not_dml() -> None:
    """A column called `delete` must not be mistaken for the DELETE statement."""
    decision = check("WITH x AS (SELECT 1) SELECT `delete` FROM x")
    assert decision.leading_keyword == "WITH"


def test_string_literal_containing_delete_is_not_dml() -> None:
    decision = check("WITH x AS (SELECT 1) SELECT 'delete from t' AS s FROM x")
    assert decision.leading_keyword == "WITH"


def test_rejected_dml_points_at_the_tool_that_works() -> None:
    """The message must not suggest `EXPLAIN UPDATE`, which the guard also rejects."""
    with pytest.raises(GuardError, match="explain_query"):
        check("UPDATE t SET c = 1")
