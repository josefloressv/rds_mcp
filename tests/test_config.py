"""Config loading, validation, and the credential-reference contract."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from rds_mcp.config import ConfigError, Profile, load_config
from rds_mcp.secrets import SecretError, clear_cache, resolve


def write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "profiles.yaml"
    path.write_text(textwrap.dedent(body))
    return path


def test_loads_and_stamps_names(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        """
        default_profile: dev
        profiles:
          dev:
            host: 127.0.0.1
            port: 3308
            user: readonly
            password_ref: env:DEV_PW
        """,
    )
    config = load_config(path)
    assert config.profiles["dev"].name == "dev"
    assert config.get(None).port == 3308
    assert config.get("dev").is_local


def test_missing_file_names_the_path(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "absent.yaml")


def test_unknown_profile_lists_alternatives(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        """
        profiles:
          dev:
            user: u
            password_ref: env:PW
        """,
    )
    config = load_config(path)
    with pytest.raises(ConfigError, match="dev"):
        config.get("prod")


def test_default_profile_must_exist(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        """
        default_profile: nope
        profiles:
          dev:
            user: u
            password_ref: env:PW
        """,
    )
    with pytest.raises(ConfigError, match="default_profile"):
        load_config(path)


def test_single_profile_needs_no_default(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        """
        profiles:
          only:
            user: u
            password_ref: env:PW
        """,
    )
    assert load_config(path).get(None).name == "only"


def test_ambiguous_default_is_an_error(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        """
        profiles:
          a: {user: u, password_ref: env:PW}
          b: {user: u, password_ref: env:PW}
        """,
    )
    with pytest.raises(ConfigError, match="no default_profile"):
        load_config(path).get(None)


def test_rejects_a_literal_password() -> None:
    """A plaintext credential must not be accepted where a reference belongs."""
    with pytest.raises(ValueError, match="unsupported password_ref"):
        Profile(user="u", password_ref="hunter2")


def test_verify_cert_requires_ca_path() -> None:
    with pytest.raises(ValueError, match="ca_path"):
        Profile(user="u", password_ref="env:PW", ssl={"verify_cert": True})


class TestSecrets:
    def setup_method(self) -> None:
        clear_cache()

    def test_env_scheme(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SOME_PW", "s3cret")
        assert resolve("env:SOME_PW") == "s3cret"

    def test_missing_env_var_is_actionable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ABSENT_PW", raising=False)
        with pytest.raises(SecretError, match="unset or empty"):
            resolve("env:ABSENT_PW")

    def test_dotenv_scheme(self, tmp_path: Path) -> None:
        env = tmp_path / ".env"
        env.write_text("# comment\nA=1\nDB_PW='quoted secret'\n")
        assert resolve("dotenv:DB_PW", dotenv_path=env) == "quoted secret"

    def test_unknown_scheme_rejected(self) -> None:
        with pytest.raises(SecretError, match="unsupported"):
            resolve("vault:/secret/db")

    def test_value_is_cached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CACHED_PW", "first")
        assert resolve("env:CACHED_PW") == "first"
        monkeypatch.setenv("CACHED_PW", "second")
        assert resolve("env:CACHED_PW") == "first"


def test_config_rejects_empty_profiles(tmp_path: Path) -> None:
    path = write(tmp_path, "profiles: {}\n")
    with pytest.raises(ConfigError, match="no profiles"):
        load_config(path)
