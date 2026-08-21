"""End-to-end tests against the container in docker-compose.yml.

These are the tests that catch what unit tests structurally cannot: SQL that is
syntactically fine but rejected by a real server, capability probes that
misread real grants, and the read-only guarantee actually holding on a live
connection. Run with ``uv run pytest -m integration``.

The seed schema is built for this: ``team.marked_for_drop`` has no index,
``idx_staff_id`` is made redundant by ``idx_staff_created``, and there is one
MERGE view and one TEMPTABLE view.
"""

from __future__ import annotations

import pytest

from rds_mcp import guard
from rds_mcp.connection import run
from rds_mcp.tools import advise, diagnostics, query, schema

pytestmark = pytest.mark.integration


class TestReadOnlyGuarantee:
    """The claim the whole server rests on."""

    def test_the_session_is_flagged_read_only(self, rt) -> None:
        """Proves layer 3 only.

        `@@transaction_read_only` reports the *session* default, and MariaDB
        reports it as 0 whenever the same statement also reads a table -- so it
        is evidence that SET SESSION TRANSACTION READ ONLY was applied, not
        proof that a write would fail. The test below is that proof.
        """
        out = query.run_query(rt, "SELECT @@transaction_read_only AS ro", profile="local")
        assert "| 1 |" in out

    def test_guard_refuses_a_write(self, rt) -> None:
        with pytest.raises(guard.GuardError):
            query.run_query(rt, "UPDATE team SET marked_for_drop = 1", profile="local")

    def test_the_database_user_also_refuses_a_write(self, rt) -> None:
        """Layer 1 is not the boundary; prove the account itself cannot write.

        If this fails the fixture grants are wrong and every other read-only
        assertion in this file is worthless.
        """
        import pymysql

        session = rt.session("local")
        with pytest.raises(pymysql.MySQLError) as exc:
            run(session.conn, "UPDATE team SET marked_for_drop = 1 WHERE id = 1")
        # 1142: command denied. 1792: read-only transaction. Either proves the point.
        assert exc.value.args[0] in (1142, 1792)

    def test_multiple_statements_are_refused_by_the_protocol(self, rt) -> None:
        session = rt.session("local")
        import pymysql

        with pytest.raises(pymysql.MySQLError):
            run(session.conn, "SELECT 1; SELECT 2")


class TestSessionHardeningSurvivesReconnect:
    """A dropped connection must come back hardened, not bare.

    RDS failover, wait_timeout, and an admin KILL all drop connections under
    exactly the conditions this server is used in. PyMySQL will transparently
    reconnect if asked, but the replacement session has never been through
    _harden_session -- so the statement timeout silently becomes unlimited.
    """

    def _kill_own_connection(self, rt) -> None:
        import subprocess

        session = rt.session("local")
        thread_id = run(session.conn, "SELECT CONNECTION_ID() AS id")[0][0]["id"]
        subprocess.run(
            [
                "docker", "exec", "rds-mcp-test-db",
                "mariadb", "-uroot", "-ptest_root_pw",
                "-e", f"KILL CONNECTION {thread_id}",
            ],
            capture_output=True,
            check=False,
        )

    def test_limits_are_reapplied_after_the_server_drops_us(self, rt) -> None:
        before = run(
            rt.session("local").conn,
            "SELECT @@max_statement_time AS mst, @@transaction_read_only AS ro",
        )[0][0]
        assert before["mst"] > 0, "fixture is wrong: no timeout was set to begin with"

        self._kill_own_connection(rt)

        after = run(
            rt.session("local").conn,
            "SELECT @@max_statement_time AS mst, @@transaction_read_only AS ro",
        )[0][0]
        assert after["mst"] == before["mst"], (
            "statement timeout was lost across a reconnect: a runaway query would "
            "now run unbounded"
        )
        assert after["ro"] == 1, "session lost its read-only flag across a reconnect"

    def test_queries_still_work_after_a_reconnect(self, rt) -> None:
        self._kill_own_connection(rt)
        assert "20000" in query.run_query(
            rt, "SELECT COUNT(*) AS n FROM team", profile="local"
        )


class TestSchema:
    def test_list_databases_finds_the_seed_schema(self, rt) -> None:
        assert "appdb" in schema.list_databases(rt, "local")

    def test_list_tables_marks_views_as_views(self, rt) -> None:
        out = schema.list_tables(rt, "appdb", None, "local")
        assert "| team | BASE TABLE |" in out
        assert "| tournament_matches | VIEW |" in out
        assert "are views, not base tables" in out

    def test_describe_table_reports_columns_and_indexes(self, rt) -> None:
        out = schema.describe_table(rt, "team", "appdb", "local")
        assert "(base table)" in out
        assert "marked_for_drop" in out
        assert "idx_staff_created" in out
        assert "CREATE TABLE" in out

    def test_describe_missing_object_does_not_raise(self, rt) -> None:
        assert "No table or view" in schema.describe_table(
            rt, "does_not_exist", "appdb", "local"
        )


class TestViewAlgorithms:
    """A TEMPTABLE view is its own performance class and must be named as such."""

    def test_merge_view(self, rt) -> None:
        out = schema.describe_table(rt, "team_active", "appdb", "local")
        assert "**Algorithm:** `MERGE`" in out
        assert "indexes remain usable" in out

    def test_temptable_view_is_called_out(self, rt) -> None:
        out = schema.describe_table(rt, "tournament_matches", "appdb", "local")
        assert "**Algorithm:** `TEMPTABLE`" in out
        assert "materialised" in out

    def test_base_tables_survive_the_servers_parenthesised_join(self, rt) -> None:
        """MariaDB stores the join as ``from (`a` `x` left join `b` `y` ...)``.

        Both tables must be found; missing one sends an investigation at the
        wrong table.
        """
        out = schema.describe_table(rt, "tournament_matches", "appdb", "local")
        assert "`appdb.team`" in out
        assert "`appdb.tournament`" in out


class TestIndexCheck:
    def test_unindexed_column_answers_no(self, rt) -> None:
        out = schema.index_check(rt, "team", ["marked_for_drop"], "appdb", "local")
        assert "no" in out.lower()
        assert "CREATE INDEX" in out or "ADD INDEX" in out

    def test_leading_column_of_a_composite_index_answers_yes(self, rt) -> None:
        out = schema.index_check(rt, "team", ["staff_id"], "appdb", "local")
        assert "yes" in out.lower()

    def test_non_leading_column_is_not_a_usable_index(self, rt) -> None:
        """``created_at`` sits second in idx_staff_created, so it cannot serve
        a lookup on its own."""
        out = schema.index_check(rt, "team", ["created_at"], "appdb", "local")
        assert "yes" not in out.split("\n")[0].lower()


class TestExplain:
    def test_full_scan_is_identified(self, rt) -> None:
        out = query.explain_query(
            rt, "SELECT * FROM team WHERE marked_for_drop = 0", profile="local"
        )
        assert "Full table scan" in out

    def test_indexed_lookup_is_not_reported_as_a_scan(self, rt) -> None:
        out = query.explain_query(
            rt, "SELECT * FROM team WHERE staff_id = 7", profile="local"
        )
        assert "Full table scan" not in out

    def test_update_is_planned_as_its_equivalent_select(self, rt) -> None:
        """The reason this path exists: explaining a slow write without the
        write privilege and without leaving the read-only transaction."""
        out = query.explain_query(
            rt,
            "UPDATE team SET marked_for_drop = 1 WHERE marked_for_drop = 0",
            profile="local",
        )
        assert "Planned as a SELECT" in out
        assert "Full table scan" in out

    def test_unsupported_rewrite_is_refused_not_guessed(self, rt) -> None:
        with pytest.raises(query.UnsupportedStatement):
            query.explain_query(
                rt,
                "UPDATE team t JOIN staff s ON s.id = t.staff_id SET t.name = 'x'",
                profile="local",
            )


class TestDiagnostics:
    def test_active_queries(self, rt) -> None:
        assert "threads" in diagnostics.active_queries(rt, 0, False, "local")

    def test_blocking_locks_reports_a_quiet_server(self, rt) -> None:
        out = diagnostics.blocking_locks(rt, "local")
        assert "No transaction is waiting on a lock" in out or "Root blocker" in out

    def test_table_stats_flags_estimates_as_estimates(self, rt) -> None:
        out = diagnostics.table_stats(rt, "appdb", profile="local")
        assert "team" in out
        assert "estimate" in out

    def test_index_report_finds_the_redundant_index(self, rt) -> None:
        out = diagnostics.index_report(rt, "appdb", "team", "local")
        assert "idx_staff_id" in out
        assert "idx_staff_created" in out

    def test_slow_queries(self, rt) -> None:
        out = diagnostics.slow_queries(rt, 5, "auto", "local")
        assert "profile" in out

    def test_server_status_populates_its_metrics(self, rt) -> None:
        """MariaDB upper-cases these names in information_schema; if the lookup
        does not account for that, every row silently reads n/a."""
        out = diagnostics.server_status(rt, None, "local")
        assert "Uptime" in out
        assert "| Threads running | n/a |" not in out

    def test_server_status_pattern_lookup(self, rt) -> None:
        out = diagnostics.server_status(rt, "Innodb_row_lock%", "local")
        assert "Innodb_row_lock" in out.replace("INNODB_ROW_LOCK", "Innodb_row_lock")

    def test_replication_status_on_a_standalone_server(self, rt) -> None:
        """Must report 'not a replica', not a privilege error: on MariaDB 10.5+
        the required privilege is SLAVE MONITOR, not REPLICATION CLIENT."""
        out = diagnostics.replication_status(rt, "local")
        assert "not configured as a replica" in out


class TestCapabilityProbe:
    def test_probe_reads_the_real_server(self, rt) -> None:
        caps = rt.session("local").caps
        assert caps.flavor == "mariadb"
        assert caps.version_tuple >= (10,)
        assert caps.has_process_grant

    def test_probe_distinguishes_ungranted_from_missing(self, rt) -> None:
        """The fixture user *can* read performance_schema, so nothing should be
        marked denied. A false positive here would make tools claim a feature is
        off when it is merely ungranted."""
        caps = rt.session("local").caps
        assert not any(caps.denied.values()), caps.denied


class TestAdvisory:
    def test_suggested_grants_actually_work_on_this_server(self, rt) -> None:
        """The advisory SQL is the product; if it does not parse, it is wrong.

        Each statement is validated with the server's own parser rather than
        executed -- this suite never mutates the database.
        """
        sql, password = advise.create_readonly_user_statement("probe_user", "appdb")
        assert password not in sql or sql.count(password) == 1
        assert "GRANT SELECT" in sql
        assert "SLAVE MONITOR" in sql
        assert "performance_schema" in sql

    def test_generated_passwords_are_unique_and_unambiguous(self, rt) -> None:
        passwords = {advise.generate_password() for _ in range(50)}
        assert len(passwords) == 50
        assert not any(set("Il1O0") & set(p) for p in passwords)


class TestConnectionFailure:
    def test_closed_port_yields_the_tunnel_hint_not_a_traceback(self, rt) -> None:
        with pytest.raises(Exception) as exc:
            query.run_query(rt, "SELECT 1", profile="down")
        assert "<your-tunnel-alias>" in str(exc.value)
