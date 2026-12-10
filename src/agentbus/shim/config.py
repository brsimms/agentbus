"""Shim configuration from environment variables."""

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from agentbus.proof import MIN_SECRET_CHARS

DEFAULT_PUSH_QUIET_S = 0.025


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ShimConfig:
    secret: str
    url: str = "http://127.0.0.1:8765"
    heartbeat_s: float = 20
    default_group: str = "default"
    # The MCP client's own tool timeout (Codex tool_timeout_sec / Claude MCP_TOOL_TIMEOUT).
    # Blocking reads always return CLIENT_TIMEOUT_MARGIN_S before it.
    client_timeout_s: float = 60
    # Push wake-ups (optional): "off", "claude" (channel notices) or "codex"
    # (`codex queue`). At most one notice per `push_interval_s`.
    push: str = "off"
    push_interval_s: float = 3
    push_quiet_s: float = (
        DEFAULT_PUSH_QUIET_S  # defer notices until the agent hasn't used the bus for this long
    )
    codex_bin: str = "codex"
    codex_app_server_socket: Path | None = None
    claude_direct: bool = False
    # Where put_blob(path) may read and get_blob(save_to) may write. Default:
    # the shim's working directory, which is the directory the client session started in.
    file_roots: tuple[Path, ...] = field(default_factory=lambda: (Path.cwd().resolve(),))

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ShimConfig":
        env = os.environ if env is None else env
        secret = env.get("BUS_SECRET", "")
        if len(secret) < MIN_SECRET_CHARS:
            raise ConfigError(
                f"BUS_SECRET is required and must be at least {MIN_SECRET_CHARS} characters "
                "(generate one with `agentbus secret new`)"
            )

        def num(key: str, default: float) -> float:
            raw = env.get(key)
            if not raw:
                return default
            try:
                value = float(raw)
            except ValueError:
                raise ConfigError(f"{key} must be a number, got {raw!r}") from None
            if not math.isfinite(value) or value <= 0:
                raise ConfigError(f"{key} must be a positive finite number, got {raw!r}")
            return value

        push = (env.get("BUS_PUSH") or "off").strip().lower()
        if push not in ("off", "claude", "codex"):
            raise ConfigError(f"BUS_PUSH must be off, claude or codex, got {push!r}")
        socket_path = env.get("BUS_CODEX_APP_SERVER_SOCKET") if push == "codex" else None
        codex_socket = Path(socket_path).expanduser() if socket_path else None
        if codex_socket is not None and not codex_socket.is_absolute():
            raise ConfigError("BUS_CODEX_APP_SERVER_SOCKET must be an absolute local socket path")
        claude_direct = env.get("BUS_CLAUDE_DIRECT", "0") if push == "claude" else "0"
        if claude_direct not in ("0", "1"):
            raise ConfigError("BUS_CLAUDE_DIRECT must be 0 or 1")

        roots_raw = env.get("BUS_FILE_ROOTS")
        if roots_raw is None:
            file_roots = (Path.cwd().resolve(),)
        else:
            parts = [p for p in roots_raw.split(os.pathsep) if p.strip()]
            if not parts:
                raise ConfigError(
                    "BUS_FILE_ROOTS is set but empty; list the directories the bus file tools "
                    "may use (or unset it for the working directory; `/` allows everything)"
                )
            file_roots = tuple(Path(p.strip()).expanduser().resolve() for p in parts)

        d = cls(secret=secret)
        return cls(
            secret=secret,
            url=(env.get("BUS_URL") or d.url).rstrip("/"),
            heartbeat_s=num("BUS_HEARTBEAT_S", d.heartbeat_s),
            default_group=env.get("BUS_DEFAULT_GROUP") or d.default_group,
            client_timeout_s=num("BUS_CLIENT_TIMEOUT_S", d.client_timeout_s),
            push=push,
            push_interval_s=num("BUS_PUSH_INTERVAL_S", d.push_interval_s),
            push_quiet_s=num("BUS_PUSH_QUIET_S", d.push_quiet_s),
            codex_bin=env.get("BUS_CODEX_BIN") or d.codex_bin,
            codex_app_server_socket=codex_socket,
            claude_direct=claude_direct == "1",
            file_roots=file_roots,
        )
