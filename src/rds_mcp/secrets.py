"""Resolve ``password_ref`` values into actual credentials.

Three schemes are supported:

``op://vault/item/field``  1Password CLI (primary path)
``env:NAME``               process environment
``dotenv:NAME``            a .env file next to the repo; development only

Resolved values are cached in memory for a short TTL so an investigation does not
re-prompt 1Password on every tool call, and are never logged or returned by any
tool.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from pathlib import Path

log = logging.getLogger(__name__)

_CACHE_TTL_SECONDS = 600
_cache: dict[str, tuple[float, str]] = {}

_SCHEMES = ("op://", "env:", "dotenv:")


class SecretError(Exception):
    """Raised when a credential reference cannot be resolved."""


def is_supported_ref(ref: str) -> bool:
    return isinstance(ref, str) and ref.startswith(_SCHEMES)


def describe_ref(ref: str) -> str:
    """A safe, loggable description of where a secret comes from.

    Deliberately returns the *reference*, never the value. For 1Password the
    field name is kept since it is not sensitive and helps diagnose typos.
    """
    return ref


def resolve(ref: str, *, dotenv_path: Path | None = None) -> str:
    """Dereference a credential reference. Never log the return value."""
    if not is_supported_ref(ref):
        raise SecretError(
            f"unsupported password_ref {ref!r}; expected one of "
            "'op://vault/item/field', 'env:NAME', 'dotenv:NAME'"
        )

    cached = _cache.get(ref)
    if cached and time.monotonic() - cached[0] < _CACHE_TTL_SECONDS:
        return cached[1]

    if ref.startswith("op://"):
        value = _resolve_op(ref)
    elif ref.startswith("env:"):
        value = _resolve_env(ref.removeprefix("env:"))
    else:
        value = _resolve_dotenv(ref.removeprefix("dotenv:"), dotenv_path)

    _cache[ref] = (time.monotonic(), value)
    return value


def clear_cache() -> None:
    _cache.clear()


def _resolve_op(ref: str) -> str:
    if shutil.which("op") is None:
        raise SecretError(
            "the 1Password CLI ('op') is not installed or not on PATH, but this "
            f"profile uses {ref}. Install it, or switch the profile to 'env:NAME'."
        )
    try:
        result = subprocess.run(
            ["op", "read", "--no-newline", ref],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise SecretError(
            f"timed out reading {ref} from 1Password. If the vault is locked, run "
            "'op signin' in a terminal and retry."
        ) from exc

    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        raise SecretError(
            f"could not read {ref} from 1Password ({stderr or 'no error output'}). "
            "If the vault is locked, run 'op signin' and retry."
        )

    value = result.stdout
    if not value:
        raise SecretError(f"1Password returned an empty value for {ref}")
    return value


def _resolve_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SecretError(
            f"environment variable {name} is unset or empty. Export it in the "
            "environment the MCP server is launched from."
        )
    return value


def _resolve_dotenv(name: str, dotenv_path: Path | None) -> str:
    path = dotenv_path or Path.cwd() / ".env"
    if not path.exists():
        raise SecretError(f"no .env file at {path} to resolve dotenv:{name}")

    log.warning(
        "resolving %s from a plaintext .env file; prefer op:// or env: outside development",
        name,
    )
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() == name:
            return value.strip().strip("'\"")
    raise SecretError(f"{name} not found in {path}")
