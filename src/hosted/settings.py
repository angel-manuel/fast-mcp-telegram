"""Configuration for hosted mode, read from the environment.

Kept apart from ``ServerConfig`` so upstream's settings class stays untouched.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

MIN_GATEWAY_KEY_LEN = 32

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"", "0", "false", "no", "off"}

_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h|d)")
_UNIT_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}


class HostedConfigError(ValueError):
    """Hosted mode is misconfigured; the server must not start."""


def parse_duration(value: str, name: str) -> float:
    """Parse ``90``, ``30s``, ``2m``, ``720h``, ``1h30m`` or ``7d`` into seconds."""
    raw = value.strip().lower()
    if not raw:
        return 0.0
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        return float(raw)
    pos = 0
    total = 0.0
    for m in _DURATION_RE.finditer(raw):
        if m.start() != pos:
            break
        total += float(m.group(1)) * _UNIT_SECONDS[m.group(2)]
        pos = m.end()
    if pos != len(raw):
        raise HostedConfigError(
            f"{name}={value!r} is not a duration (examples: 90s, 2m, 720h, 7d)"
        )
    return total


def _env_bool(name: str) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise HostedConfigError(f"{name}={raw!r} must be true or false")


def _env_int(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise HostedConfigError(f"{name}={raw!r} must be an integer") from None
    if value < minimum:
        raise HostedConfigError(f"{name} must be at least {minimum}, got {value}")
    return value


def _load_secret(name: str) -> str:
    """Read ``NAME`` or the file named by ``NAME_FILE`` (not both)."""
    value = os.environ.get(name, "")
    file_name = os.environ.get(f"{name}_FILE", "").strip()
    if value and file_name:
        raise HostedConfigError(f"set {name} or {name}_FILE, not both")
    if file_name:
        try:
            value = Path(file_name).read_text(encoding="utf-8")
        except OSError as e:
            raise HostedConfigError(f"cannot read {name}_FILE: {e}") from None
    return value.strip()


@dataclass(frozen=True)
class HostedSettings:
    """Hosted-mode settings. ``enabled`` is False outside hosted mode."""

    enabled: bool
    gateway_key: str = ""
    max_sessions: int = 20
    session_idle_ttl_seconds: float = 0.0
    lock_wait_seconds: float = 0.0
    lease_ttl_seconds: float = 30.0
    pairing_ttl_seconds: float = 300.0
    touch_interval_seconds: float = 60.0
    sweep_interval_seconds: float = 60.0
    # Postgres DSN for session storage (``DATABASE_URL``). Holds a password:
    # kept out of repr so no log line or traceback can print it.
    database_url: str = field(default="", repr=False)

    @classmethod
    def from_env(cls) -> HostedSettings:
        if not _env_bool("HOSTED_MODE"):
            return cls(enabled=False)

        key = _load_secret("GATEWAY_KEY")
        if not key:
            raise HostedConfigError(
                "HOSTED_MODE=true needs GATEWAY_KEY (or GATEWAY_KEY_FILE): every "
                "request must carry it in X-Gateway-Key. Generate one with "
                "`openssl rand -hex 32`."
            )
        if len(key) < MIN_GATEWAY_KEY_LEN:
            raise HostedConfigError(
                f"GATEWAY_KEY must be at least {MIN_GATEWAY_KEY_LEN} characters, "
                f"got {len(key)}"
            )

        idle = parse_duration(
            os.environ.get("SESSION_IDLE_TTL", ""), "SESSION_IDLE_TTL"
        )
        if 0 < idle < 3600:
            raise HostedConfigError("SESSION_IDLE_TTL must be at least 1h (or unset)")
        lock_wait = parse_duration(os.environ.get("LOCK_WAIT", ""), "LOCK_WAIT")
        lease_ttl = parse_duration(
            os.environ.get("LOCK_LEASE_TTL", "") or "30s", "LOCK_LEASE_TTL"
        )
        if lease_ttl < 10:
            raise HostedConfigError("LOCK_LEASE_TTL must be at least 10s")
        pairing_ttl = parse_duration(
            os.environ.get("PAIRING_TTL", "") or "5m", "PAIRING_TTL"
        )
        if not 60 <= pairing_ttl <= 1800:
            raise HostedConfigError("PAIRING_TTL must be between 1m and 30m")

        database_url = _load_secret("DATABASE_URL")
        if database_url and _env_bool("S3_SESSION_STORAGE"):
            raise HostedConfigError(
                "set DATABASE_URL (Postgres) or S3_SESSION_STORAGE=true, not both"
            )
        if database_url and not database_url.startswith(
            ("postgres://", "postgresql://")
        ):
            raise HostedConfigError(
                "DATABASE_URL must be a postgres:// or postgresql:// DSN"
            )

        return cls(
            enabled=True,
            database_url=database_url,
            gateway_key=key,
            max_sessions=_env_int("MAX_SESSIONS", 20, 1),
            session_idle_ttl_seconds=idle,
            lock_wait_seconds=lock_wait,
            lease_ttl_seconds=lease_ttl,
            pairing_ttl_seconds=pairing_ttl,
        )


@lru_cache(maxsize=1)
def hosted_settings() -> HostedSettings:
    """Process-wide hosted settings (read once)."""
    return HostedSettings.from_env()


def hosted_enabled() -> bool:
    return hosted_settings().enabled
