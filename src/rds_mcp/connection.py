"""Connection management: preflight, session hardening, read-only transactions.

Everything here exists to make writes impossible even if ``guard.py`` were to
miss something. A connection is opened without multi-statement support, put into
a read-only session, and every tool body runs inside an explicit read-only
transaction that is always rolled back.
"""

from __future__ import annotations

import contextlib
import logging
import socket
import time
from collections.abc import Iterator
from typing import Any

import pymysql

from rds_mcp import secrets
from rds_mcp.config import Profile

log = logging.getLogger(__name__)

PREFLIGHT_TIMEOUT_SECONDS = 2.0


class ConnectionError_(Exception):
    """Raised when a database cannot be reached or the session cannot be secured."""


def port_is_open(host: str, port: int, timeout: float = PREFLIGHT_TIMEOUT_SECONDS) -> bool:
    """Cheap TCP check, used to tell 'tunnel is down' from 'database is broken'."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def preflight(profile: Profile) -> None:
    """Fail early, and usefully, when nothing is listening on the local port."""
    if port_is_open(profile.host, profile.port):
        return

    hint = profile.tunnel_hint
    if hint:
        detail = f"Open the tunnel first:\n    {hint}"
    elif profile.is_local:
        detail = (
            "This profile points at a locally forwarded port, so an SSH tunnel is "
            "probably not running. Set 'tunnel_hint' in the profile to record the "
            "command that opens it."
        )
    else:
        detail = "Check the host is reachable and the port is correct."

    raise ConnectionError_(
        f"nothing is listening on {profile.address} for profile '{profile.name}'.\n{detail}"
    )


class ConnectionPool:
    """One cached connection per profile, reopened when the server drops it."""

    def __init__(self) -> None:
        self._connections: dict[str, pymysql.connections.Connection] = {}

    def get(self, profile: Profile) -> pymysql.connections.Connection:
        existing = self._connections.get(profile.name)
        if existing is not None:
            # reconnect=False is deliberate. PyMySQL's transparent reconnect
            # hands back a brand-new session that has never been through
            # _harden_session, so the read-only flag and -- worse -- the
            # statement timeout are silently gone, and nothing surfaces it.
            # Drop it and rebuild through _connect() instead, which hardens.
            try:
                existing.ping(reconnect=False)
                return existing
            except Exception:
                log.info(
                    "connection for profile %s went away; reopening and re-applying "
                    "session limits",
                    profile.name,
                )
                self._close(profile.name)

        conn = _connect(profile)
        self._connections[profile.name] = conn
        return conn

    def _close(self, name: str) -> None:
        conn = self._connections.pop(name, None)
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    def close_all(self) -> None:
        for name in list(self._connections):
            self._close(name)


def _connect(profile: Profile) -> pymysql.connections.Connection:
    preflight(profile)
    password = secrets.resolve(profile.password_ref)

    try:
        conn = pymysql.connect(
            host=profile.host,
            port=profile.port,
            user=profile.user,
            password=password,
            database=profile.database,
            charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor,
            autocommit=False,
            connect_timeout=10,
            read_timeout=profile.limits.timeout_seconds + 5,
            # CLIENT.MULTI_STATEMENTS is deliberately absent: without it the server
            # refuses stacked statements regardless of what the guard did.
            client_flag=0,
            **_ssl_options(profile),
        )
    except pymysql.MySQLError as exc:
        raise ConnectionError_(_explain_connect_failure(profile, exc)) from exc

    _harden_session(conn, profile)
    return conn


def _ssl_options(profile: Profile) -> dict[str, Any]:
    """Translate profile SSL settings into PyMySQL kwargs.

    PyMySQL treats a falsy ``ssl`` argument as *preferred* — it attempts TLS but
    silently falls back to plaintext. Since profiles usually reach a database
    across a forwarded port, "enabled" has to mean *required*, so the dict passed
    here is always truthy.
    """
    if not profile.ssl.enabled:
        return {"ssl_disabled": True}

    options: dict[str, Any] = {}
    if profile.ssl.ca_path:
        options["ca"] = profile.ssl.ca_path

    if profile.ssl.verify_cert:
        options["verify_mode"] = True
        # Through an SSH tunnel the client connects to 127.0.0.1 while the
        # certificate names the real database endpoint, so hostname verification
        # can never succeed. Verify the chain, skip the name.
        options["check_hostname"] = not profile.is_local
    else:
        # Encrypted but unverified. Explicit, so it cannot be mistaken for
        # PyMySQL's silent plaintext fallback.
        options["verify_mode"] = False
        options["check_hostname"] = False

    return {"ssl": options}


def _explain_connect_failure(profile: Profile, exc: pymysql.MySQLError) -> str:
    code = exc.args[0] if exc.args else None
    base = f"could not connect to {profile.address} as '{profile.user}' "
    base += f"(profile '{profile.name}'): {exc}"
    if code == 1045:
        return base + (
            f"\nAccess denied — check the credential at {profile.password_ref} "
            "and that the user may connect from this host."
        )
    if code == 1049:
        return base + f"\nDatabase {profile.database!r} does not exist on this server."
    return base


def _harden_session(conn: pymysql.connections.Connection, profile: Profile) -> None:
    """Put the session into a state where writes fail at the server."""
    timeout = profile.limits.timeout_seconds
    with conn.cursor() as cur:
        cur.execute("SELECT VERSION() AS v")
        row = cur.fetchone() or {}
        version = str(row.get("v", ""))
        is_mariadb = "mariadb" in version.lower()

        statements = ["SET SESSION TRANSACTION READ ONLY"]
        if is_mariadb:
            # MariaDB: seconds, may be fractional.
            statements.append(f"SET SESSION max_statement_time = {timeout}")
        else:
            # MySQL: milliseconds, SELECT only.
            statements.append(f"SET SESSION max_execution_time = {timeout * 1000}")
        statements.append("SET SESSION innodb_lock_wait_timeout = 5")

        for statement in statements:
            try:
                cur.execute(statement)
            except pymysql.MySQLError as exc:
                # A restricted user may lack rights to some session vars. The
                # read-only transaction below is the guarantee that matters, so
                # log and continue rather than failing the whole connection.
                log.warning("could not apply %r: %s", statement, exc)

    conn.commit()


@contextlib.contextmanager
def read_only_cursor(
    conn: pymysql.connections.Connection,
) -> Iterator[pymysql.cursors.DictCursor]:
    """Run a tool body in an explicit read-only transaction, always rolled back."""
    cur = conn.cursor()
    try:
        cur.execute("START TRANSACTION READ ONLY")
        yield cur
    finally:
        with contextlib.suppress(Exception):
            conn.rollback()
        with contextlib.suppress(Exception):
            cur.close()


def run(
    conn: pymysql.connections.Connection, sql: str, args: tuple[Any, ...] | None = None
) -> tuple[list[dict[str, Any]], float]:
    """Execute one read-only statement, returning its rows and elapsed seconds."""
    started = time.monotonic()
    with read_only_cursor(conn) as cur:
        cur.execute(sql, args)
        rows = list(cur.fetchall() or [])
    return rows, time.monotonic() - started
