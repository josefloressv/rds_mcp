"""The seam that keeps engine-specific SQL out of the tool layer.

Only MariaDB/MySQL is implemented today. A second engine means a new module
here, not edits scattered through ``tools/``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class Capabilities:
    """What a given server and user can actually be asked.

    Diagnostic views differ sharply between MariaDB and MySQL and across
    versions, so tools consult this instead of assuming, and report a clear
    reason when something is unavailable.
    """

    version: str = ""
    flavor: str = "unknown"  # "mariadb" | "mysql"
    version_tuple: tuple[int, ...] = ()

    performance_schema: bool = False
    statement_digests: bool = False
    index_io_stats: bool = False
    slow_log_table: bool = False
    slow_query_log: bool = False
    log_output: str = ""
    long_query_time: float | None = None

    innodb_trx: bool = False
    lock_waits_source: str | None = None  # which view blocking_locks can use
    view_table_usage: bool = False

    grants: list[str] = field(default_factory=list)
    has_process_grant: bool = False
    has_replication_grant: bool = False
    # The privilege that actually permits reading replica status, which is not
    # the same name on every server -- see MariaDBEngine._replication_privilege.
    replication_privilege: str = "REPLICATION CLIENT"

    # Capability name -> True when it exists but this user may not read it.
    # Distinguishes "turn the feature on" from "grant the privilege".
    denied: dict[str, bool] = field(default_factory=dict)

    notes: list[str] = field(default_factory=list)

    def require(self, attribute: str, explanation: str) -> None:
        """Raise a helpful message instead of letting raw SQL fail."""
        if not getattr(self, attribute, False):
            raise CapabilityError(explanation)


class CapabilityError(Exception):
    """Raised when a diagnostic is unavailable on this server or to this user."""


class Engine(Protocol):
    name: str

    def probe(self, conn: Any) -> Capabilities: ...
