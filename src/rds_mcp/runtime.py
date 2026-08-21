"""Shared state for the tool layer: config, connections, and probe results.

Tools receive a profile name and need three things — the profile, a hardened
connection, and the capability probe for that server. Threading those through
one object keeps the tool functions short and makes the probe cache a single
concern rather than something every tool re-implements.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rds_mcp.config import Config, Profile, load_config
from rds_mcp.connection import ConnectionPool
from rds_mcp.engines.base import Capabilities
from rds_mcp.engines.mariadb import MariaDBEngine


@dataclass
class Session:
    """Everything a tool needs to talk to one profile's database."""

    profile: Profile
    conn: Any
    caps: Capabilities
    engine: MariaDBEngine


class Runtime:
    def __init__(self) -> None:
        self._config: Config | None = None
        self._pool = ConnectionPool()
        self._caps: dict[str, Capabilities] = {}
        self._engine = MariaDBEngine()

    @property
    def config(self) -> Config:
        # Loaded lazily so a bad config surfaces as a tool error rather than
        # preventing the server from starting at all.
        if self._config is None:
            self._config = load_config()
        return self._config

    def reload(self) -> None:
        self._config = None
        self._caps.clear()
        self._pool.close_all()

    def profile(self, name: str | None) -> Profile:
        return self.config.get(name)

    def session(self, name: str | None) -> Session:
        profile = self.profile(name)
        conn = self._pool.get(profile)
        caps = self._caps.get(profile.name)
        if caps is None:
            caps = self._engine.probe(conn)
            self._caps[profile.name] = caps
        return Session(profile=profile, conn=conn, caps=caps, engine=self._engine)

    def close(self) -> None:
        self._pool.close_all()
