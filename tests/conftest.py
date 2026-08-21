"""Shared fixtures.

Integration tests talk to the MariaDB container defined in ``docker-compose.yml``
and are skipped when it is not listening. Start it with ``docker compose up -d``
and run them with ``uv run pytest -m integration``.
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest
import yaml

# Matches docker-compose.yml. Not a secret: this account exists only inside a
# throwaway local container and is granted nothing but SELECT.
TEST_HOST = "127.0.0.1"
TEST_PORT = 3307
TEST_DB = "appdb"
TEST_USER = "readonly"
TEST_PASSWORD = "test_readonly_pw"


def _port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout):
            return True
    except OSError:
        return False


@pytest.fixture(scope="session")
def container_available() -> bool:
    return _port_open(TEST_HOST, TEST_PORT)


@pytest.fixture(scope="session")
def config_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A profiles.yaml pointing at the test container.

    Written per-run rather than committed so the suite never depends on a file
    the developer may have edited for their own environment.
    """
    path = tmp_path_factory.mktemp("cfg") / "profiles.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "default_profile": "local",
                "profiles": {
                    "local": {
                        "engine": "mariadb",
                        "host": TEST_HOST,
                        "port": TEST_PORT,
                        "database": TEST_DB,
                        "user": TEST_USER,
                        "password_ref": f"env:{_PASSWORD_ENV}",
                        "ssl": {"enabled": False},
                        "limits": {"max_rows": 200, "timeout_seconds": 15},
                    },
                    # A port with nothing behind it, to exercise the preflight
                    # path that must produce the tunnel hint rather than a
                    # socket traceback.
                    "down": {
                        "engine": "mariadb",
                        "host": TEST_HOST,
                        "port": 3399,
                        "database": TEST_DB,
                        "user": TEST_USER,
                        "password_ref": f"env:{_PASSWORD_ENV}",
                        "tunnel_hint": "ssh -f -N <your-tunnel-alias>",
                    },
                },
            }
        )
    )
    return path


_PASSWORD_ENV = "RDS_MCP_TEST_PASSWORD"


@pytest.fixture
def rt(monkeypatch: pytest.MonkeyPatch, config_path: Path, container_available: bool):
    """A Runtime wired to the test container, closed after each test."""
    if not container_available:
        pytest.skip(
            f"no database on {TEST_HOST}:{TEST_PORT}; run `docker compose up -d`"
        )

    from rds_mcp import secrets as secrets_module
    from rds_mcp.runtime import Runtime

    monkeypatch.setenv(_PASSWORD_ENV, TEST_PASSWORD)
    monkeypatch.setenv("RDS_MCP_CONFIG", str(config_path))
    secrets_module.clear_cache()

    runtime = Runtime()
    try:
        yield runtime
    finally:
        runtime.close()
