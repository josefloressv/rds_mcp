"""Profile configuration loading and validation.

Profiles describe *how to reach* a database, never the credential itself: the
``password_ref`` field holds a reference that ``secrets.resolve`` dereferences at
connect time. This keeps the config file safe to store outside the repo without
it becoming a secret in its own right.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

CONFIG_ENV_VAR = "RDS_MCP_CONFIG"
DEFAULT_CONFIG_PATH = "~/.config/rds-mcp/profiles.yaml"


class ConfigError(Exception):
    """Raised when the profile config is missing, malformed, or invalid."""


class SSLSettings(BaseModel):
    enabled: bool = True
    verify_cert: bool = False
    ca_path: str | None = None

    @model_validator(mode="after")
    def _ca_required_for_verification(self) -> SSLSettings:
        if self.verify_cert and not self.ca_path:
            raise ValueError(
                "ssl.verify_cert requires ssl.ca_path. Managed database certificates "
                "are usually signed by a provider CA that is not in the system trust "
                "store, so download that CA bundle and point ca_path at it."
            )
        return self


class Limits(BaseModel):
    max_rows: int = Field(default=200, ge=1, le=10_000)
    timeout_seconds: int = Field(default=15, ge=1, le=300)


class Profile(BaseModel):
    name: str = ""
    engine: Literal["mariadb", "mysql"] = "mariadb"
    host: str = "127.0.0.1"
    port: int = Field(default=3306, ge=1, le=65535)
    database: str | None = None
    user: str
    password_ref: str
    tunnel_hint: str | None = None
    ssl: SSLSettings = Field(default_factory=SSLSettings)
    limits: Limits = Field(default_factory=Limits)

    @field_validator("password_ref")
    @classmethod
    def _known_scheme(cls, v: str) -> str:
        from rds_mcp.secrets import is_supported_ref

        if not is_supported_ref(v):
            raise ValueError(
                f"unsupported password_ref {v!r}; expected one of "
                "'op://vault/item/field', 'env:NAME', 'dotenv:NAME'"
            )
        return v

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def is_local(self) -> bool:
        """True when the profile points at a locally forwarded port."""
        return self.host in ("127.0.0.1", "localhost", "::1")


class Config(BaseModel):
    default_profile: str | None = None
    profiles: dict[str, Profile]

    def get(self, name: str | None) -> Profile:
        """Resolve a profile by name, falling back to the configured default."""
        key = name or self.default_profile
        if key is None:
            if len(self.profiles) == 1:
                key = next(iter(self.profiles))
            else:
                raise ConfigError(
                    "no profile given and no default_profile set; available: "
                    + ", ".join(sorted(self.profiles))
                )
        if key not in self.profiles:
            raise ConfigError(
                f"unknown profile {key!r}; available: " + ", ".join(sorted(self.profiles))
            )
        return self.profiles[key]


def config_path() -> Path:
    """Location of the profile config, honouring the override env var."""
    raw = os.environ.get(CONFIG_ENV_VAR) or DEFAULT_CONFIG_PATH
    return Path(raw).expanduser()


def load_config(path: Path | None = None) -> Config:
    """Load and validate the profile config.

    Raises ConfigError with an actionable message rather than leaking pydantic
    or yaml internals to the MCP client.
    """
    target = path or config_path()
    if not target.exists():
        raise ConfigError(
            f"config file not found at {target}. Copy profiles.example.yaml there, "
            f"or point {CONFIG_ENV_VAR} at your own file."
        )

    try:
        raw = yaml.safe_load(target.read_text()) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"could not parse {target}: {exc}") from exc

    if not isinstance(raw, dict) or "profiles" not in raw:
        raise ConfigError(f"{target} must contain a top-level 'profiles' mapping")

    try:
        config = Config.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid config in {target}:\n{exc}") from exc

    if not config.profiles:
        raise ConfigError(f"{target} defines no profiles")

    # Stamp each profile with its own key so tools can report which one they used.
    for key, profile in config.profiles.items():
        profile.name = key

    if config.default_profile and config.default_profile not in config.profiles:
        raise ConfigError(
            f"default_profile {config.default_profile!r} is not among the defined "
            "profiles: " + ", ".join(sorted(config.profiles))
        )

    return config
