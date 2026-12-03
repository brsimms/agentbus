"""Hub configuration from environment variables."""

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DB_PATH = Path("~/.agentbus/hub.sqlite").expanduser()
DEFAULT_BLOB_DIR = Path("~/.agentbus/blobs").expanduser()
DEFAULT_ARCHIVE_DIR = Path("~/.agentbus/archive").expanduser()


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class HubConfig:
    admin_token: str
    db_path: Path = DEFAULT_DB_PATH
    blob_dir: Path = DEFAULT_BLOB_DIR
    archive_dir: Path = DEFAULT_ARCHIVE_DIR
    host: str = "127.0.0.1"
    port: int = 8765
    # Host names the hub answers to besides loopback and IP addresses (see hosts.py).
    allowed_hosts: frozenset[str] = frozenset()
    liveness_grace_s: int = 60
    session_expiry_s: int = 604800
    read_hard_cap_s: int = 540
    read_poll_fallback_s: float = 5
    sweep_interval_s: float = 30
    delivery_lease_s: int = 60
    idempotency_ttl_s: int = 86400
    allow_group_autocreate: bool = True
    max_body_chars: int = 20000
    max_blob_bytes: int = 20971520
    # A blob is an orphan only once it's this old: between put_blob and the send that refers
    # to it, a blob is legitimately unreferenced.
    blob_orphan_grace_s: int = 3600

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "HubConfig":
        env = os.environ if env is None else env
        admin_token = env.get("ADMIN_TOKEN", "")
        if not admin_token and env.get("ADMIN_TOKEN_FILE"):
            # e.g. a container secret mounted as a file, so the token isn't in the environment
            token_file = Path(env["ADMIN_TOKEN_FILE"]).expanduser()
            try:
                admin_token = token_file.read_text().strip()
            except OSError as e:
                raise ConfigError(
                    f"ADMIN_TOKEN_FILE: cannot read {token_file}: {e.strerror}"
                ) from None
        if not admin_token:
            raise ConfigError("ADMIN_TOKEN (or ADMIN_TOKEN_FILE) is required")

        def path(key: str, default: Path) -> Path:
            return Path(env[key]).expanduser() if env.get(key) else default

        def num[T: (int, float)](
            key: str, default: T, kind: type[T], maximum: T | None = None
        ) -> T:
            raw = env.get(key)
            if raw is None or raw == "":
                return default
            try:
                value = kind(raw)
            except ValueError:
                raise ConfigError(f"{key} must be a number, got {raw!r}") from None
            if not math.isfinite(value) or value <= 0:
                raise ConfigError(f"{key} must be a positive finite number, got {raw!r}")
            if maximum is not None and value > maximum:
                raise ConfigError(f"{key} must be at most {maximum}, got {raw!r}")
            return value

        def flag(key: str, default: bool) -> bool:
            raw = env.get(key)
            if raw is None or raw == "":
                return default
            if raw.lower() in ("1", "true", "yes", "on"):
                return True
            if raw.lower() in ("0", "false", "no", "off"):
                return False
            raise ConfigError(f"{key} must be a boolean, got {raw!r}")

        def hosts(key: str) -> frozenset[str]:
            names = [h.strip().lower() for h in env.get(key, "").split(",") if h.strip()]
            for h in names:
                if h != "*" and not re.fullmatch(r"[a-z0-9_.-]+", h):
                    raise ConfigError(f"{key}: {h!r} is not a host name (no scheme, port or path)")
            return frozenset(names)

        d = cls(admin_token=admin_token)
        return cls(
            admin_token=admin_token,
            db_path=path("BUS_DB_PATH", d.db_path),
            blob_dir=path("BUS_BLOB_DIR", d.blob_dir),
            archive_dir=path("BUS_ARCHIVE_DIR", d.archive_dir),
            host=env.get("BUS_HOST") or d.host,
            port=num("BUS_PORT", d.port, int, maximum=65535),
            allowed_hosts=hosts("BUS_ALLOWED_HOSTS"),
            liveness_grace_s=num("LIVENESS_GRACE_S", d.liveness_grace_s, int),
            session_expiry_s=num("SESSION_EXPIRY_S", d.session_expiry_s, int),
            read_hard_cap_s=num("READ_HARD_CAP_S", d.read_hard_cap_s, int),
            read_poll_fallback_s=num("READ_POLL_FALLBACK_S", d.read_poll_fallback_s, float),
            sweep_interval_s=num("SWEEP_INTERVAL_S", d.sweep_interval_s, float),
            delivery_lease_s=num("DELIVERY_LEASE_S", d.delivery_lease_s, int),
            idempotency_ttl_s=num("IDEMPOTENCY_TTL_S", d.idempotency_ttl_s, int),
            allow_group_autocreate=flag("ALLOW_GROUP_AUTOCREATE", d.allow_group_autocreate),
            max_body_chars=num("MAX_BODY_CHARS", d.max_body_chars, int),
            max_blob_bytes=num("MAX_BLOB_BYTES", d.max_blob_bytes, int),
            blob_orphan_grace_s=num("BLOB_ORPHAN_GRACE_S", d.blob_orphan_grace_s, int),
        )
