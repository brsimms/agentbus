"""Client installation for `agentbus setup` / `agentbus uninstall`.

Setup is convergent: every run reads what is installed now, works out the desired state, and
changes only what differs. It can be re-run at any time, e.g. to repair a half-finished or stale
installation (a moved venv, a lost or half-replaced config, a launcher left behind). Settings come
from, in order: command-line flags, the existing installation, the saved installation state, then
defaults. So a repair keeps the installation's secret, URL, timeout, notification choice and extra
settings unless told otherwise.

What it manages, per client:
- Claude Code: the user-scope MCP server entry (through the `claude mcp` CLI, which owns
  ~/.claude.json) and, with notifications, the `claude-bus` launcher.
- Codex: the `[mcp_servers.<name>]` table in ~/.codex/config.toml (edited textually, verified by
  re-parsing the whole file before writing, with a backup).
- Claude Desktop: `mcpServers.<name>` in claude_desktop_config.json (read-modify-write of the
  JSON, with a backup). No notifications; file roots are required.
- Antigravity CLI: an `agentbus` plugin holding the MCP server, written under
  ~/.agentbus/clients/antigravity/ and installed with `agy plugin install` (Antigravity copies it
  and owns the copy). The secret stays out of the plugin, so it lives only in setup's private
  files and changing it needs no reinstall: the shim reads it from BUS_SECRET_FILE. No
  notifications.
- All: the saved installation state, ~/.agentbus/clients/<client>.json (mode 600): the secret,
  settings and the complete entry setup is about to install, written *before* any config change.
  A run interrupted half-way (or a config that was lost) is completed from it on the next run,
  and a reinstall after `uninstall` resumes the same agent names.

Setup owns the transport (command/args/type, and any url/header keys left from another
transport), the timeouts, and the BUS_* variables it sets. Everything else in the entry (other env
vars, Codex's per-tool approvals, ...) is carried over. Anything it can't change safely (an
unparseable file, a launcher it didn't write) is reported, never overwritten. Output never
contains a secret.
"""

import copy
import datetime as dt
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from agentbus.proof import MIN_SECRET_CHARS, new_secret

DEFAULT_URL = "http://127.0.0.1:8765"
DEFAULT_TIMEOUT_S = 600
# Claude Desktop's tool timeout is unverified, so it gets the shim's own default.
DESKTOP_TIMEOUT_S = 60
# Antigravity's MCP tool timeout when the entry has no `timeoutSeconds`.
AGY_DEFAULT_TOOL_TIMEOUT_S = 180
PLUGIN_NAME = "agentbus"
CLIENTS = ("claude", "codex", "desktop", "antigravity")
LABELS = {
    "claude": "Claude Code",
    "codex": "Codex",
    "desktop": "Claude Desktop",
    "antigravity": "Antigravity CLI",
}

LAUNCHER_MARK = "# written by `agentbus setup claude --push`"
DEFAULT_LAUNCHER = Path("~/.local/bin/claude-bus")

PUSH_EXPLAINER = {
    "claude": (
        "Notifications (optional, off by default). When a message arrives for an agent whose turn "
        'has ended, the bus can nudge it with a short notice such as "agentbus: 2 unread '
        'messages, latest from lead" when its inbox has a new unread batch. In '
        "Claude Code this uses channels, a research preview: Claude Code only accepts them from "
        "a session started with `--dangerously-load-development-channels server:<name>`, and "
        "warns about development channels when it starts. Setup can install a `claude-bus` "
        "launcher that adds the flag for you; plain `claude` keeps working without "
        "notifications. Without notifications everything still works: agents just don't see new "
        "messages until they next check the bus."
    ),
    "codex": (
        "Notifications (optional, off by default). When a message arrives for an agent whose turn "
        'has ended, the bus can nudge it with a short notice such as "agentbus: 2 unread '
        'messages, latest from lead" when its inbox has a new unread batch. For '
        "Codex the bus runs `codex queue`, which adds the notice to the session as a message; a "
        "busy session gets it when its current turn ends. Without notifications everything "
        "still works: agents just don't see new messages until they next check the bus."
    ),
}

# Env vars setup owns; any other env var in an entry belongs to the user and is kept.
MANAGED_ENV = ("BUS_URL", "BUS_SECRET", "BUS_CLIENT_TIMEOUT_S", "BUS_PUSH")
# Entry keys that select or configure a transport. The bus shim is a plain stdio command, so
# any of these left from another transport would make the entry invalid.
CLAUDE_TRANSPORT_KEYS = ("type", "command", "args", "url", "headers", "oauth", "transport")
CODEX_TRANSPORT_KEYS = (
    "command", "args", "url", "bearer_token", "bearer_token_env_var", "http_headers",
    "env_http_headers", "transport", "type",
)  # fmt: skip


# paths


def shim_path() -> Path:
    return Path(sys.executable).parent / "bus-shim"


def codex_config_path() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"


def claude_config_path() -> Path:
    return Path.home() / ".claude.json"


def desktop_config_path() -> Path:
    """Desktop isn't officially on Linux; the XDG path just gives the code an answer there.
    Windows is deferred: setup refuses it."""
    name = Path("Claude") / "claude_desktop_config.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / name
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / name


def state_path(client: str) -> Path:
    return Path.home() / ".agentbus" / "clients" / f"{client}.json"


def antigravity_dir() -> Path:
    """Setup's own files for Antigravity: the secret file and the plugin it installs."""
    return state_path("antigravity").parent / "antigravity"


def antigravity_secret_path() -> Path:
    return antigravity_dir() / "secret"


# results


@dataclass
class Report:
    """What setup/uninstall found and did, one line per item."""

    lines: list[tuple[str, str]] = field(default_factory=list)  # (mark, message)
    notes: list[str] = field(default_factory=list)  # follow-up advice, printed at the end

    def ok(self, msg: str) -> None:
        self.lines.append(("ok", msg))

    def fixed(self, msg: str) -> None:
        self.lines.append(("done", msg))

    def plan(self, msg: str) -> None:
        self.lines.append(("todo", msg))

    def warn(self, msg: str) -> None:
        self.lines.append(("warn", msg))

    def error(self, msg: str) -> None:
        self.lines.append(("FAIL", msg))

    @property
    def failed(self) -> bool:
        return any(mark == "FAIL" for mark, _ in self.lines)

    def render(self) -> str:
        out = [f"[{mark:<4}] {msg}" for mark, msg in self.lines]
        if self.notes:
            out += ["", *self.notes]
        return "\n".join(out)


def _redact(text: str, secret: str, placeholder: str = "<secret>") -> str:
    """Setup output never shows an installation secret, raw or in the escaped forms it takes
    inside JSON or TOML strings (a secret may contain quotes, backslashes or non-ASCII)."""
    if not secret:
        return text
    forms = {secret, json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1]}
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, placeholder)
    return text


# files


def _atomic_write(path: Path, data: str, mode: int) -> None:
    """Write via a fresh temp file created with `mode` (never wider, whatever the umask or a
    leftover temp file), then rename over `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.agentbus-{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as f:
            fd = -1
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    finally:
        if fd != -1:
            os.close(fd)
    os.replace(tmp, path)


# settings and the saved installation state


@dataclass
class Settings:
    url: str
    secret: str
    timeout_s: int
    push: bool


def _usable_secret(value: Any) -> bool:
    return isinstance(value, str) and len(value) >= MIN_SECRET_CHARS


def _check_new_secret(value: str) -> str | None:
    """A secret given on the command line: an error message, or None if it's acceptable."""
    if len(value) < MIN_SECRET_CHARS:
        return f"--secret must be at least {MIN_SECRET_CHARS} characters"
    if value != value.strip() or any(c.isspace() or not c.isprintable() for c in value):
        return "--secret must not contain spaces or control characters (a copy-paste slip?)"
    return None


def _int(value: Any) -> int | None:
    try:
        n = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n > 0 else None


def _env(entry: Any) -> dict[str, Any]:
    env = entry.get("env") if isinstance(entry, dict) else None
    return env if isinstance(env, dict) else {}


def load_state(client: str) -> dict[str, Any] | None:
    """The saved state, or None. JSON, so the secret round-trips exactly."""
    try:
        state = json.loads(state_path(client).read_text())
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def save_state(
    client: str, s: Settings, config: dict[str, Any] | str, report: Report, apply: bool
) -> None:
    """Record what this run is about to install, before anything changes, marked pending until
    `mark_complete` (so a retry knows the last run was cut short and finishes *its* plan rather
    than trusting a half-updated live config). `config` is the entry (Claude, JSON) or the
    table as TOML text (Codex, which may hold dates)."""
    path = state_path(client)
    state = {"version": 1, "settings": asdict(s), "config": config, "complete": False}
    current = load_state(client)
    if current is not None and {**current, "complete": False} == state:
        if apply and path.stat().st_mode & 0o777 != 0o600:
            path.chmod(0o600)  # repair permissions even when the content is right
        return
    if not apply:
        report.plan(f"save the installation state to {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    _atomic_write(path, json.dumps(state, indent=2) + "\n", 0o600)
    report.fixed(f"saved the installation state to {path}")


def mark_complete(client: str, report: Report, apply: bool) -> None:
    """Every step of this run succeeded: the saved state now describes the live installation."""
    state = load_state(client)
    if not apply or report.failed or state is None or state.get("complete") is True:
        return
    state["complete"] = True
    _atomic_write(state_path(client), json.dumps(state, indent=2) + "\n", 0o600)


def _pending(saved: dict[str, Any] | None) -> bool:
    """The last run saved its plan but didn't finish."""
    return saved is not None and saved.get("complete") is False


@dataclass
class Baseline:
    """What the installation is now: the live entry, else the saved state's."""

    entry: dict[str, Any] | None  # the client's entry (live, or from the saved state)
    source: str  # "config", "saved" or "none"
    saved: dict[str, Any] | None  # the saved state, if any


def resolve(
    client: str,
    base: Baseline,
    push_now: bool | None,
    *,
    url: str | None,
    secret: str | None,
    timeout_s: int | None,
    push: bool | None,
    ask: Callable[[str], bool],
    report: Report,
    default_timeout_s: int = DEFAULT_TIMEOUT_S,
    current_secret: str | None = None,
) -> Settings | None:
    """Flags win; then the baseline (live config, else saved state); then defaults (a new
    secret; ask about notifications on a fresh interactive install). `current_secret` is the
    live installation's secret when it isn't in the entry (Antigravity's secret file)."""
    env = _env(base.entry)
    saved = (base.saved or {}).get("settings") or {}
    if secret is not None:
        if problem := _check_new_secret(secret):
            report.error(problem)
            return None
        chosen = secret
    elif _usable_secret(current_secret):
        chosen = current_secret  # type: ignore[assignment]
    elif _usable_secret(env.get("BUS_SECRET")):
        chosen = env["BUS_SECRET"]
    elif _usable_secret(saved.get("secret")):
        chosen = saved["secret"]  # the config lost it; the saved copy keeps names resumable
        report.ok(f"reusing the secret from the saved installation state {state_path(client)}")
    else:
        chosen = new_secret()
        if base.source == "config":
            report.warn(
                "the existing config had no usable secret; generated a new one. Names claimed "
                "with the old secret can't be resumed until an admin runs "
                "`agentbus agents release GROUP NAME`"
            )
    base_url = env.get("BUS_URL") if isinstance(env.get("BUS_URL"), str) else None
    chosen_url = (url or base_url or saved.get("url") or DEFAULT_URL).rstrip("/")
    chosen_timeout = (
        timeout_s
        or _int(env.get("BUS_CLIENT_TIMEOUT_S"))
        or _int(saved.get("timeout_s"))
        or default_timeout_s
    )
    if push is None:
        if push_now is not None:
            push = push_now
        elif isinstance(saved.get("push"), bool):
            push = saved["push"]
        else:
            push = ask(client)
    return Settings(chosen_url, chosen, chosen_timeout, push)


def _merged_env(base: dict[str, Any] | None, managed: dict[str, str]) -> dict[str, Any]:
    keep = {k: v for k, v in _env(base).items() if k not in MANAGED_ENV and k not in managed}
    return managed | keep


def _managed_env(s: Settings) -> dict[str, str]:
    return {"BUS_URL": s.url, "BUS_SECRET": s.secret, "BUS_CLIENT_TIMEOUT_S": str(s.timeout_s)}


# Claude Code


def claude_entry(s: Settings, base: dict[str, Any] | None = None) -> dict[str, Any]:
    """The user-scope entry, in the shape Claude Code stores it (compared field by field).
    BUS_PUSH is never in it: for Claude it's set by the launcher."""
    keep = {k: v for k, v in (base or {}).items() if k not in (*CLAUDE_TRANSPORT_KEYS, "env")}
    return keep | {
        "type": "stdio",
        "command": str(shim_path()),
        "args": [],
        "env": _merged_env(base, _managed_env(s)),
    }


def launcher_script(name: str, timeout_s: int) -> str:
    """Notifications are on exactly for sessions started this way: the flag lets Claude Code
    accept channel events, and BUS_PUSH (inherited by the bus shim) makes the shim send them. A
    plain `claude` launch has neither, so it's honestly pull-only. Agent view is turned off
    because a backgrounded session runs without either."""
    ms = timeout_s * 1000
    return (
        "#!/bin/sh\n"
        f"{LAUNCHER_MARK}: Claude Code with agentbus notifications.\n"
        "export BUS_PUSH=claude\n"
        "# Agent view would move this session into a background process without the channels\n"
        "# flag (or BUS_PUSH), silently ending notifications; keep it in this terminal.\n"
        "export CLAUDE_CODE_DISABLE_AGENT_VIEW=1\n"
        "# The tool timeout must cover the bus's longest wait; raise it if unset or too low.\n"
        f'[ "${{MCP_TOOL_TIMEOUT:-0}}" -ge {ms} ] 2>/dev/null || MCP_TOOL_TIMEOUT={ms}\n'
        "export MCP_TOOL_TIMEOUT\n"
        f'exec claude --dangerously-load-development-channels server:{name} "$@"\n'
    )


def _is_our_launcher(path: Path) -> bool:
    try:
        return path.is_file() and LAUNCHER_MARK in path.read_text(errors="replace")
    except OSError:
        return False


@dataclass
class ClaudeState:
    readable: bool = True
    entry: dict[str, Any] | None = None  # user scope
    shadows: list[str] = field(default_factory=list)  # project dirs with a local-scope entry


def read_claude(name: str, report: Report) -> ClaudeState:
    path = claude_config_path()
    if not path.exists():
        return ClaudeState()
    try:
        cfg = json.loads(path.read_text())
        if not isinstance(cfg, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as e:
        report.error(
            f"Claude Code: can't read {path} ({e}). It belongs to Claude Code, so setup won't "
            "edit it: start `claude` once (it repairs or recreates it), or restore it, then "
            "re-run setup"
        )
        return ClaudeState(readable=False)
    state = ClaudeState()
    servers = cfg.get("mcpServers")
    if isinstance(servers, dict) and isinstance(servers.get(name), dict):
        state.entry = servers[name]
    projects = cfg.get("projects")
    for proj, data in projects.items() if isinstance(projects, dict) else ():
        local = data.get("mcpServers") if isinstance(data, dict) else None
        if isinstance(local, dict) and name in local:
            state.shadows.append(str(proj))
    return state


def _diff(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Human-readable differences between two entries/tables (secrets never printed)."""
    out = []
    for key, value in new.items():
        if key != "env" and old.get(key) != value:
            out.append(f"{key}: {old.get(key)!r} -> {value!r}")
    old_env, new_env = _env(old), _env(new)
    for key, value in new_env.items():
        if old_env.get(key) != value:
            out.append("BUS_SECRET (new secret)" if key == "BUS_SECRET" else f"{key}={value}")
    out += [f"remove env {k}" for k in old_env if k not in new_env]
    out += [f"remove {k}" for k in old if k not in new]
    return out


def _run(cmd: list[str]) -> tuple[bool, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return proc.returncode == 0, (proc.stderr.strip() or proc.stdout.strip())


def setup_claude(
    *,
    name: str,
    url: str | None,
    secret: str | None,
    timeout_s: int | None,
    push: bool | None,
    launcher: Path,
    apply: bool,
    ask: Callable[[str], bool],
) -> Report:
    report = Report()
    launcher = launcher.expanduser()
    if not _shim_ok(report):
        return report
    state = read_claude(name, report)
    if not state.readable:
        return report
    saved = load_state("claude")
    saved_entry = (saved or {}).get("config")
    saved_push = ((saved or {}).get("settings") or {}).get("push")
    push_now: bool | None = None
    if _pending(saved) and isinstance(saved_entry, dict):
        # The last run was cut short: finish its plan (entry, launcher, every setting).
        base = Baseline(saved_entry, "pending", saved)
        report.ok(f"Claude Code: completing the interrupted setup saved in {state_path('claude')}")
        push_now = saved_push if isinstance(saved_push, bool) else None
    elif state.entry is not None:
        base = Baseline(state.entry, "config", saved)
    elif isinstance(saved_entry, dict):
        base = Baseline(saved_entry, "saved", saved)  # e.g. a lost config
        report.ok(f"Claude Code: restoring the installation from {state_path('claude')}")
    else:
        base = Baseline(None, "none", saved)
    if push_now is None:
        # Our launcher means on (even if the entry went missing); a BUS_PUSH left in the entry
        # by an older setup also means on (it moves into the launcher below).
        if _is_our_launcher(launcher) or _env(base.entry).get("BUS_PUSH") == "claude":
            push_now = True
        elif base.source == "config":
            push_now = False
    s = resolve(
        "claude", base, push_now,
        url=url, secret=secret, timeout_s=timeout_s, push=push, ask=ask, report=report,
    )  # fmt: skip
    if s is None:
        return report
    desired = claude_entry(s, base.entry)
    # Saved before anything changes: a run that stops half-way (old entry removed, new one not
    # added) is completed from this on the next run, with every setting intact.
    save_state("claude", s, desired, report, apply)
    add = ["claude", "mcp", "add-json", name, json.dumps(desired), "-s", "user"]

    if state.entry == desired:
        report.ok(f"Claude Code: MCP server `{name}` is up to date")
    else:
        if state.entry is None:
            what, done, detail = "add", "added", ""
        else:
            what, done = "update", "updated"
            detail = ": " + ", ".join(_diff(state.entry, desired))
        if not apply:
            report.plan(f"Claude Code: {what} MCP server `{name}` (user scope){detail}")
        elif shutil.which("claude") is None:
            report.error(
                "Claude Code: `claude` is not on PATH, so setup can't change its config. Put "
                "Claude Code's `claude` command on PATH and re-run `agentbus setup claude`"
            )
        else:
            if state.entry is not None:
                ok, out = _run(["claude", "mcp", "remove", name, "-s", "user"])
                if not ok:
                    report.error(
                        f"Claude Code: `claude mcp remove` failed: {_redact(out, s.secret)}"
                    )
                    return report
            ok, out = _run(add)
            after = read_claude(name, Report()).entry
            if not ok or after != desired:
                problem = _redact(out, s.secret) or "the entry isn't as expected afterwards"
                report.error(
                    f"Claude Code: adding MCP server `{name}` failed ({problem}). Re-run setup: "
                    "it completes the installation from the saved state"
                )
                return report
            report.fixed(f"Claude Code: {done} MCP server `{name}`{detail}")
            report.notes.append(
                "Restart Claude Code sessions to pick it up (`claude --continue` keeps the "
                "conversation)."
            )
    for proj in state.shadows:
        report.warn(
            f"Claude Code: a project-local `{name}` server in {proj} overrides this one there. "
            f"If it's stale, remove it: cd {shlex.quote(proj)} && claude mcp remove {name} -s local"
        )
    _sync_launcher(name, s, launcher, apply, report)
    if not s.push:
        report.notes.append(
            "Start Claude Code with a matching tool timeout: "
            f"MCP_TOOL_TIMEOUT={s.timeout_s * 1000} claude"
        )
    mark_complete("claude", report, apply)
    return report


def _sync_launcher(name: str, s: Settings, launcher: Path, apply: bool, report: Report) -> None:
    script = launcher_script(name, s.timeout_s)
    exists, ours = launcher.exists() or launcher.is_symlink(), _is_our_launcher(launcher)
    if s.push:
        if exists and not ours:
            report.warn(
                f"notifications: {launcher} exists and wasn't written by setup; not touching it. "
                f"Pass --launcher PATH, or use this script:\n{script}"
            )
            return
        if exists and launcher.read_text() == script and os.access(launcher, os.X_OK):
            report.ok(f"notifications: launcher {launcher} is up to date")
        elif not apply:
            report.plan(f"notifications: {'update' if exists else 'install'} launcher {launcher}")
        else:
            _atomic_write(launcher, script, 0o755)
            report.fixed(
                f"notifications: {'updated' if exists else 'installed'} launcher {launcher}"
            )
        on_path = str(launcher.parent) in os.environ.get("PATH", "").split(os.pathsep)
        hint = (
            "" if on_path else f" ({launcher.parent} isn't on your PATH: add it, or run {launcher})"
        )
        report.notes.append(
            f"Notifications: start Claude Code with `{launcher.name}`{hint}. It adds "
            f"`--dangerously-load-development-channels server:{name}` (Claude Code warns about "
            "development channels at startup). Plain `claude` works as before, without "
            "notifications."
        )
    elif exists and ours:
        if not apply:
            report.plan(f"notifications off: remove launcher {launcher}")
        else:
            launcher.unlink()
            report.fixed(f"notifications off: removed launcher {launcher}")


def _shim_ok(report: Report) -> bool:
    shim = shim_path()
    if shim.exists() and os.access(shim, os.X_OK):
        return True
    report.error(
        f"the bus shim isn't installed at {shim}. Run `uv sync` in the agentbus checkout, then "
        "re-run setup with `uv run agentbus setup ...`"
    )
    return False


# Codex


_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")


def toml_str(value: str) -> str:
    """A TOML basic string. JSON string syntax is valid TOML when non-ASCII stays literal."""
    return json.dumps(value, ensure_ascii=False)


def toml_key(key: str) -> str:
    return key if _BARE_KEY.fullmatch(key) else toml_str(key)


def codex_server(s: Settings, base: dict[str, Any] | None = None) -> dict[str, Any]:
    """The [mcp_servers.<name>] table setup writes, as data (used to verify the file). Keys
    setup doesn't own (e.g. `tools.<tool>.approval_mode`, which Codex writes when you approve a
    tool for good) are kept."""
    managed = _managed_env(s) | ({"BUS_PUSH": "codex"} if s.push else {})
    keep = {k: v for k, v in (base or {}).items() if k not in CODEX_TRANSPORT_KEYS}
    return keep | {
        "command": str(shim_path()),
        "env": _merged_env(base, managed),
        "startup_timeout_sec": 20,
        "tool_timeout_sec": s.timeout_s,
    }


def _toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int | float):
        return repr(v)
    if isinstance(v, str):
        return toml_str(v)
    if isinstance(v, dt.datetime | dt.date | dt.time):
        return v.isoformat()  # TOML's date/time syntax is ISO 8601
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{toml_key(k)} = {_toml_value(x)}" for k, x in v.items()) + " }"
    raise ValueError(f"can't write {type(v).__name__} values")  # the caller refuses to edit


def _toml_table(path: list[str], table: dict[str, Any]) -> str:
    """`[a.b]` with its plain keys (and `env` inline, as setup always writes it), then nested
    tables as their own sections."""
    lines = ["[" + ".".join(toml_key(p) for p in path) + "]"]
    subtables = []
    for key, value in table.items():
        if isinstance(value, dict) and key != "env":
            subtables.append((key, value))
        else:
            lines.append(f"{toml_key(key)} = {_toml_value(value)}")
    out = "\n".join(lines) + "\n"
    for key, value in subtables:
        out += "\n" + _toml_table([*path, key], value)
    return out


def codex_block(name: str, s: Settings, base: dict[str, Any] | None = None) -> str:
    return _toml_table(["mcp_servers", name], codex_server(s, base))


def _header_path(line: str) -> list[str] | None:
    """The key path of a `[table]` / `[[array]]` header line, decoded by TOML's own rules
    (quoted keys, escapes, comments), or None if the line isn't a header."""
    if not line.lstrip().startswith("["):
        return None
    try:
        doc = tomllib.loads(line)
    except tomllib.TOMLDecodeError:
        return None  # e.g. a line of a multi-line array value
    path: list[str] = []
    node: Any = doc
    while True:
        if isinstance(node, list) and node:
            node = node[-1]
        if not isinstance(node, dict) or len(node) != 1:
            break
        key = next(iter(node))
        path.append(key)
        node = node[key]
    return path or None


def _scan(line: str, open_delim: str | None) -> str | None:
    """TOML lexing for one line: returns the multi-line string delimiter (a triple double or
    single quote) still open at its end, or None. Comments and single-line strings (with
    escapes) are skipped, so quote characters inside them don't count."""
    i, n = 0, len(line)
    while i < n:
        if open_delim is not None:  # inside a multi-line string: find its end
            if open_delim == '"""' and line[i] == "\\":
                i += 2
                continue
            if line.startswith(open_delim, i):
                i += 3
                while i < n and line[i] == open_delim[0]:  # up to two quotes may end the value
                    i += 1
                open_delim = None
                continue
            i += 1
            continue
        c = line[i]
        if c == "#":
            return None  # the rest is a comment
        if line.startswith('"""', i) or line.startswith("'''", i):
            open_delim = line[i : i + 3]
            i += 3
            continue
        if c in "\"'":
            i += 1
            while i < n and line[i] != c:
                i += 2 if c == '"' and line[i] == "\\" else 1
            i += 1
            continue
        i += 1
    return open_delim


def without_server(text: str, name: str) -> str:
    """`text` minus the `[mcp_servers.<name>]` table and its sub-tables (textual; the caller
    verifies the result by parsing)."""
    out: list[str] = []
    skipping = False
    in_multiline: str | None = None  # the open triple-quote delimiter, if inside a string
    for line in text.splitlines(keepends=True):
        if in_multiline is None:
            path = _header_path(line)
            if path is not None:
                skipping = path[:2] == ["mcp_servers", name]
        in_multiline = _scan(line, in_multiline)
        if not skipping:
            out.append(line)
    result = "".join(out)
    return re.sub(r"\n{3,}$", "\n\n", result)


def _join(text: str, block: str) -> str:
    if not text.strip():
        return block
    sep = "" if text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
    return text + sep + block


def _codex_doc(report: Report) -> tuple[str, dict[str, Any]] | None:
    path = codex_config_path()
    try:
        text = path.read_text() if path.exists() else ""
        doc = tomllib.loads(text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        report.error(
            f"Codex: {path} can't be parsed ({e}); not touching it. Fix the file (or move it "
            "aside), then re-run setup"
        )
        return None
    if not isinstance(doc.get("mcp_servers", {}), dict):
        report.error(f"Codex: {path}: mcp_servers is not a table; not touching it")
        return None
    return text, doc


def _backed_up_write(path: Path, text: str, report: Report) -> None:
    """Back up, then write with the file's current permissions (new files: 600, since it holds
    the secret)."""
    mode = 0o600
    if path.exists():
        mode = path.stat().st_mode & 0o777
        backup = path.with_name(f"{path.name}.bak-{dt.datetime.now(dt.UTC):%Y%m%dT%H%M%S%fZ}")
        _atomic_write(backup, path.read_text(), mode)
        report.notes.append(f"Backed up {path} to {backup}.")
    _atomic_write(path, text, mode)


def _write_codex(text: str, report: Report) -> None:
    _backed_up_write(codex_config_path(), text, report)


def _same_but(before: dict[str, Any], after: dict[str, Any], name: str) -> bool:
    """`after` equals `before` apart from `mcp_servers.<name>`."""
    a, b = copy.deepcopy(after), copy.deepcopy(before)
    for doc in (a, b):
        servers = doc.get("mcp_servers")
        if isinstance(servers, dict):
            servers.pop(name, None)
            if not servers:
                doc.pop("mcp_servers")
    return a == b


def setup_codex(
    *,
    name: str,
    url: str | None,
    secret: str | None,
    timeout_s: int | None,
    push: bool | None,
    apply: bool,
    ask: Callable[[str], bool],
) -> Report:
    report = Report()
    if not _shim_ok(report):
        return report
    parsed = _codex_doc(report)
    if parsed is None:
        return report
    text, before = parsed
    existing = before.get("mcp_servers", {}).get(name)
    existing = existing if isinstance(existing, dict) else None
    saved = load_state("codex")
    saved_table = None
    if isinstance((saved or {}).get("config"), str):
        try:
            saved_table = tomllib.loads(saved["config"]).get("mcp_servers", {}).get(name)
        except tomllib.TOMLDecodeError:
            saved_table = None
    if _pending(saved) and isinstance(saved_table, dict):
        base = Baseline(saved_table, "pending", saved)
        report.ok(f"Codex: completing the interrupted setup saved in {state_path('codex')}")
    elif existing is not None:
        base = Baseline(existing, "config", saved)
    elif isinstance(saved_table, dict):
        base = Baseline(saved_table, "saved", saved)
        report.ok(f"Codex: restoring the installation from {state_path('codex')}")
    else:
        base = Baseline(None, "none", saved)
    push_now = (_env(base.entry).get("BUS_PUSH") == "codex") if base.source != "none" else None
    s = resolve(
        "codex", base, push_now,
        url=url, secret=secret, timeout_s=timeout_s, push=push, ask=ask, report=report,
    )  # fmt: skip
    if s is None:
        return report
    desired = codex_server(s, base.entry)
    try:
        block = _toml_table(["mcp_servers", name], desired)
    except ValueError:
        block = codex_block(name, s)  # extras setup can't write: verification below refuses
    path = codex_config_path()
    save_state("codex", s, block, report, apply)  # first, as for Claude
    if existing == desired:
        report.ok(f"Codex: [mcp_servers.{name}] in {path} is up to date")
    else:
        what, done = ("add", "added") if existing is None else ("update", "updated")
        detail = "" if existing is None else ": " + ", ".join(_diff(existing, desired))
        proposed = _join(without_server(text, name), block)
        # Verify the whole new file: it must parse, contain exactly our server, and leave
        # everything else as it was (textual editing can't handle e.g. an inline
        # `mcp_servers = {...}` or keys of our table defined elsewhere).
        try:
            after = tomllib.loads(proposed)
            safe = after.get("mcp_servers", {}).get(name) == desired and _same_but(
                before, after, name
            )
        except tomllib.TOMLDecodeError:
            safe = False
        if not safe:
            report.error(
                f"Codex: can't safely edit {path} (its structure doesn't allow it); not touching "
                f"it. Replace any [mcp_servers.{name}] by hand with:\n"
                + _redact(block, s.secret, f"<the secret in {state_path('codex')}>")
            )
            return report
        if not apply:
            report.plan(f"Codex: {what} [mcp_servers.{name}] in {path}{detail}")
        else:
            _write_codex(proposed, report)
            report.fixed(f"Codex: {done} [mcp_servers.{name}] in {path}{detail}")
            report.notes.append(
                "Restart Codex sessions to pick it up (`codex resume --last` keeps the "
                "conversation)."
            )
    if s.push:
        report.ok("Codex: notifications on (BUS_PUSH=codex)")
    mark_complete("codex", report, apply)
    return report


# Claude Desktop


def desktop_entry(s: Settings, roots: str, base: dict[str, Any] | None = None) -> dict[str, Any]:
    """Claude Code's entry shape minus `type`. `command` is absolute: Desktop doesn't inherit the
    shell's PATH. BUS_FILE_ROOTS is set because a GUI app has no project directory."""
    keep = {k: v for k, v in (base or {}).items() if k not in (*CLAUDE_TRANSPORT_KEYS, "env")}
    managed = _managed_env(s) | {"BUS_FILE_ROOTS": roots}
    return keep | {"command": str(shim_path()), "args": [], "env": _merged_env(base, managed)}


def _check_roots(raw: str) -> tuple[str | None, str | None]:
    """(the roots as absolute paths, None) or (None, the problem)."""
    parts = [p.strip() for p in raw.split(os.pathsep) if p.strip()]
    if not parts:
        return None, "--file-roots is empty"
    missing = [p for p in parts if not Path(p).expanduser().is_dir()]
    if missing:
        return None, f"not a directory: {', '.join(missing)}"
    return os.pathsep.join(str(Path(p).expanduser().resolve()) for p in parts), None


def _desktop_roots(flag: str | None, base: dict[str, Any] | None, report: Report) -> str | None:
    if flag is not None:
        roots, problem = _check_roots(flag)
        if problem:
            report.error(f"Claude Desktop: --file-roots: {problem}")
        return roots
    kept = _env(base).get("BUS_FILE_ROOTS")
    if isinstance(kept, str) and kept.strip():
        if _check_roots(kept)[1]:
            report.warn(f"Claude Desktop: BUS_FILE_ROOTS {kept}: some of it no longer exists")
        return kept
    report.error(
        "Claude Desktop needs --file-roots DIR[:DIR]: the directories its bus file tools may "
        "read and write (a desktop app has no project directory to default to)"
    )
    return None


def _platform_ok(label: str, report: Report) -> bool:
    if sys.platform != "win32":
        return True
    # The shim is bus-shim.exe there and the file writes use POSIX modes; none of it is built
    # or verified yet.
    report.error(f"{label}: Windows isn't supported yet (agentbus's shim hasn't been ported to it)")
    return False


def _desktop_platform_ok(report: Report) -> bool:
    return _platform_ok("Claude Desktop", report)


def _desktop_doc(report: Report) -> dict[str, Any] | None:
    """The whole config file (a missing one is empty), or None if it can't be edited safely."""
    path = desktop_config_path()
    try:
        doc = json.loads(path.read_text()) if path.exists() else {}
        if not isinstance(doc, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as e:
        report.error(
            f"Claude Desktop: {path} can't be parsed ({e}); not touching it. Fix the file (or "
            "move it aside), then re-run setup"
        )
        return None
    if not isinstance(doc.get("mcpServers", {}), dict):
        report.error(f"Claude Desktop: {path}: mcpServers is not an object; not touching it")
        return None
    return doc


def _write_desktop(doc: dict[str, Any], report: Report) -> None:
    text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    _backed_up_write(desktop_config_path(), text, report)


def setup_desktop(
    *,
    name: str,
    url: str | None,
    secret: str | None,
    timeout_s: int | None,
    file_roots: str | None,
    apply: bool,
) -> Report:
    report = Report()
    if not _desktop_platform_ok(report) or not _shim_ok(report):
        return report
    doc = _desktop_doc(report)
    if doc is None:
        return report
    path = desktop_config_path()
    servers = doc.get("mcpServers", {})
    existing = servers.get(name)
    if name in servers and not isinstance(existing, dict):  # null too: present, not absent
        report.error(f"Claude Desktop: {path}: mcpServers.{name} is not an object; not touching it")
        return report
    saved = load_state("desktop")
    saved_entry = (saved or {}).get("config")
    if _pending(saved) and isinstance(saved_entry, dict):
        base = Baseline(saved_entry, "pending", saved)
        report.ok(
            f"Claude Desktop: completing the interrupted setup saved in {state_path('desktop')}"
        )
    elif existing is not None:
        base = Baseline(existing, "config", saved)
    elif isinstance(saved_entry, dict):
        base = Baseline(saved_entry, "saved", saved)
        report.ok(f"Claude Desktop: restoring the installation from {state_path('desktop')}")
    else:
        base = Baseline(None, "none", saved)
    roots = _desktop_roots(file_roots, base.entry, report)
    if roots is None:
        return report
    s = resolve(
        "desktop", base, False,
        url=url, secret=secret, timeout_s=timeout_s, push=False, ask=lambda _: False,
        report=report, default_timeout_s=DESKTOP_TIMEOUT_S,
    )  # fmt: skip
    if s is None:
        return report
    desired = desktop_entry(s, roots, base.entry)
    save_state("desktop", s, desired, report, apply)  # first, as for the others
    if existing == desired:
        report.ok(f"Claude Desktop: MCP server `{name}` is up to date")
    else:
        what, done = ("add", "added") if existing is None else ("update", "updated")
        detail = "" if existing is None else ": " + ", ".join(_diff(existing, desired))
        if not apply:
            report.plan(f"Claude Desktop: {what} MCP server `{name}` in {path}{detail}")
        else:
            new = copy.deepcopy(doc)
            new.setdefault("mcpServers", {})[name] = desired
            _write_desktop(new, report)
            report.fixed(f"Claude Desktop: {done} MCP server `{name}` in {path}{detail}")
            report.notes.append(
                "Restart Claude Desktop (quit it fully, then reopen it) to pick it up. It has no "
                "notifications: ask it to `read` the bus when you expect messages."
            )
    mark_complete("desktop", report, apply)
    return report


# Antigravity CLI

AGY = "Antigravity CLI"
# Keys of an Antigravity MCP entry that select or configure a transport (`serverUrl` is its
# legacy spelling of `url`).
AGY_TRANSPORT_KEYS = ("command", "args", "url", "serverUrl", "headers", "type", "timeoutSeconds")


def _agy(args: list[str]) -> tuple[bool, str, str]:
    """Run `agy ARGS`: (succeeded, stdout, stderr)."""
    proc = subprocess.run(["agy", *args], capture_output=True, text=True)
    return proc.returncode == 0, proc.stdout.strip(), proc.stderr.strip()


def antigravity_entry(
    s: Settings, roots: str | None, base: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The plugin's MCP server entry. No secret: the shim reads it from BUS_SECRET_FILE.
    Antigravity starts the shim in the plugin's directory, so the file roots come from the PWD
    it inherits (the directory `agy` was started in) unless BUS_FILE_ROOTS says otherwise."""
    keep = {k: v for k, v in (base or {}).items() if k not in (*AGY_TRANSPORT_KEYS, "env")}
    managed = {
        "BUS_URL": s.url,
        "BUS_SECRET_FILE": str(antigravity_secret_path()),
        "BUS_CLIENT_TIMEOUT_S": str(s.timeout_s),
        "BUS_FILE_ROOTS_FROM": "pwd",
    } | ({"BUS_FILE_ROOTS": roots} if roots else {})
    env = _merged_env(base, managed)  # also drops a stray BUS_SECRET
    return keep | {
        "command": str(shim_path()), "args": [], "env": env, "timeoutSeconds": s.timeout_s,
    }  # fmt: skip


def antigravity_plugin(name: str, entry: dict[str, Any]) -> dict[str, str]:
    """The plugin's files, by name."""
    from importlib.metadata import version

    manifest = {
        "name": PLUGIN_NAME,
        "version": version("agentbus"),
        "description": "agentbus: messages between coding agents (the bus MCP server).",
    }
    return {
        "plugin.json": json.dumps(manifest, indent=2) + "\n",
        "mcp_config.json": json.dumps({"mcpServers": {name: entry}}, indent=2) + "\n",
    }


def agy_plugin(report: Report) -> tuple[bool, dict[str, Any] | None]:
    """(could ask, the installed agentbus plugin from `agy plugin list --json`, or None)."""
    ok, out, err = _agy(["plugin", "list", "--json"])
    try:
        plugins = json.loads(out) if ok else None
    except ValueError:
        plugins = None
    if not isinstance(plugins, list):
        report.error(f"{AGY}: `agy plugin list --json` failed: {err or out or 'no output'}")
        return False, None
    found = [p for p in plugins if isinstance(p, dict) and p.get("name") == PLUGIN_NAME]
    return True, (found[0] if found else None)


def _installed_files(info: dict[str, Any] | None) -> dict[str, str | None]:
    path = Path(str((info or {}).get("path") or "/nonexistent"))
    out: dict[str, str | None] = {}
    for f in ("plugin.json", "mcp_config.json"):
        try:
            out[f] = (path / f).read_text()
        except OSError:
            out[f] = None
    return out


def _agy_servers(info: dict[str, Any] | None) -> dict[str, Any] | None:
    """The installed plugin's `mcpServers`, or None (missing or unreadable)."""
    try:
        servers = json.loads(_installed_files(info)["mcp_config.json"] or "")["mcpServers"]
    except (ValueError, KeyError, TypeError):
        return None
    return servers if isinstance(servers, dict) else None


def installed_agy_entry(info: dict[str, Any] | None, name: str) -> dict[str, Any] | None:
    """The bus entry in the installed plugin, or None (missing or unreadable)."""
    entry = (_agy_servers(info) or {}).get(name)
    return entry if isinstance(entry, dict) else None


def _read_private(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _sync_secret_file(secret: str, report: Report, apply: bool) -> None:
    path = antigravity_secret_path()
    try:
        if path.read_text() == secret + "\n" and path.stat().st_mode & 0o777 == 0o600:
            return
    except (OSError, UnicodeDecodeError):
        pass  # missing or unreadable: rewrite it
    if not apply:
        report.plan(f"{AGY}: write the secret file {path} (mode 600)")
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    _atomic_write(path, secret + "\n", 0o600)
    report.fixed(f"{AGY}: wrote the secret file {path} (mode 600)")


def setup_antigravity(
    *,
    name: str,
    url: str | None,
    secret: str | None,
    timeout_s: int | None,
    file_roots: str | None,
    apply: bool,
) -> Report:
    report = Report()
    if not _platform_ok(AGY, report) or not _shim_ok(report):
        return report
    if shutil.which("agy") is None:
        report.error(f"{AGY}: `agy` is not on PATH; install it (or fix PATH), then re-run setup")
        return report
    asked, info = agy_plugin(report)
    if not asked:
        return report
    existing = installed_agy_entry(info, name)
    saved = load_state("antigravity")
    saved_entry = (saved or {}).get("config")
    if _pending(saved) and isinstance(saved_entry, dict):
        base = Baseline(saved_entry, "pending", saved)
        report.ok(f"{AGY}: completing the interrupted setup saved in {state_path('antigravity')}")
    elif existing is not None:
        base = Baseline(existing, "config", saved)
    elif isinstance(saved_entry, dict):
        base = Baseline(saved_entry, "saved", saved)
        if info is None:
            report.ok(f"{AGY}: restoring the installation from {state_path('antigravity')}")
    else:
        base = Baseline(None, "none", saved)
    roots = None
    if file_roots is not None:
        roots, problem = _check_roots(file_roots)
        if problem:
            report.error(f"{AGY}: --file-roots: {problem}")
            return report
    # The secret file belongs to the live installation. A pending setup or a restore from the
    # saved state uses the saved secret, which may be one the file hasn't caught up with yet.
    current = _read_private(antigravity_secret_path()) if base.source == "config" else None
    s = resolve(
        "antigravity", base, False,
        url=url, secret=secret, timeout_s=timeout_s, push=False, ask=lambda _: False,
        report=report, current_secret=current,
    )  # fmt: skip
    if s is None:
        return report
    desired = antigravity_entry(s, roots, base.entry)
    save_state("antigravity", s, desired, report, apply)  # first, as for the others
    _sync_secret_file(s.secret, report, apply)
    files = antigravity_plugin(name, desired)
    if _installed_files(info) == files:
        report.ok(f"{AGY}: the agentbus plugin is up to date")
    else:
        source = antigravity_dir() / PLUGIN_NAME
        what = "install" if info is None else "reinstall"
        detail = "" if existing is None else ": " + ", ".join(_diff(existing, desired) or ["files"])
        if not apply:
            report.plan(f"{AGY}: {what} the agentbus plugin (agy plugin install {source}){detail}")
        else:
            for fname, text in files.items():
                _atomic_write(source / fname, text, 0o600)
            ok, out, err = _agy(["plugin", "install", str(source)])
            _, info = agy_plugin(Report())
            if ok and _installed_files(info) == files:
                report.fixed(f"{AGY}: {what}ed the agentbus plugin{detail}")
                report.notes.append(
                    "Restart Antigravity CLI sessions to pick it up (`agy -c` continues the last "
                    "conversation). It has no notifications: agents wait for replies with "
                    "`read(wait=true)`. Antigravity asks before each bus tool call unless you "
                    f"allow them, e.g. `mcp({PLUGIN_NAME}_{name}/*)` in its permission settings."
                )
            else:
                report.error(
                    f"{AGY}: `agy plugin install` failed: "
                    + _redact(err or out or "the installed plugin doesn't match", s.secret)
                )
    if info is not None and info.get("enabled") is False:
        report.error(
            f"{AGY}: the agentbus plugin is disabled; run `agy plugin enable {PLUGIN_NAME}`"
        )
    mark_complete("antigravity", report, apply)
    return report


# uninstall


def uninstall_claude(*, name: str, launcher: Path, apply: bool) -> Report:
    report = Report()
    launcher = launcher.expanduser()
    state = read_claude(name, report)
    if state.readable:
        if state.entry is None:
            report.ok(f"Claude Code: no user-scope MCP server `{name}`")
        elif not apply:
            report.plan(f"Claude Code: remove MCP server `{name}` (user scope)")
        elif shutil.which("claude") is None:
            report.error(
                f"Claude Code: `claude` is not on PATH. Run: claude mcp remove {name} -s user"
            )
        else:
            ok, out = _run(["claude", "mcp", "remove", name, "-s", "user"])
            if ok and read_claude(name, Report()).entry is None:
                report.fixed(f"Claude Code: removed MCP server `{name}`")
            else:
                secret = _env(state.entry).get("BUS_SECRET")
                report.error(
                    "Claude Code: `claude mcp remove` failed: "
                    + _redact(out, secret if isinstance(secret, str) else "")
                )
        for proj in state.shadows:
            report.warn(
                f"Claude Code: a project-local `{name}` server remains in {proj}: "
                f"cd {shlex.quote(proj)} && claude mcp remove {name} -s local"
            )
    if launcher.exists() or launcher.is_symlink():
        if not _is_our_launcher(launcher):
            report.warn(f"{launcher} wasn't written by setup; leaving it")
        elif not apply:
            report.plan(f"remove launcher {launcher}")
        else:
            launcher.unlink()
            report.fixed(f"removed launcher {launcher}")
    return report


def uninstall_codex(*, name: str, apply: bool) -> Report:
    report = Report()
    path = codex_config_path()
    if not path.exists():
        report.ok(f"Codex: {path} doesn't exist; nothing to remove")
        return report
    parsed = _codex_doc(report)
    if parsed is None:
        return report
    text, before = parsed
    if name not in before.get("mcp_servers", {}):
        report.ok(f"Codex: no [mcp_servers.{name}] in {path}")
        return report
    proposed = without_server(text, name)
    try:
        after = tomllib.loads(proposed)
        safe = name not in after.get("mcp_servers", {}) and _same_but(before, after, name)
    except tomllib.TOMLDecodeError:
        safe = False
    if not safe:
        report.error(f"Codex: can't safely edit {path}; remove [mcp_servers.{name}] by hand")
    elif not apply:
        report.plan(f"Codex: remove [mcp_servers.{name}] from {path}")
    else:
        _write_codex(proposed, report)
        report.fixed(f"Codex: removed [mcp_servers.{name}] from {path}")
    return report


def uninstall_desktop(*, name: str, apply: bool) -> Report:
    report = Report()
    if not _desktop_platform_ok(report):
        return report
    path = desktop_config_path()
    if not path.exists():
        report.ok(f"Claude Desktop: {path} doesn't exist; nothing to remove")
        return report
    doc = _desktop_doc(report)
    if doc is None:
        return report
    if name not in doc.get("mcpServers", {}):
        report.ok(f"Claude Desktop: no MCP server `{name}` in {path}")
    elif not apply:
        report.plan(f"Claude Desktop: remove MCP server `{name}` from {path}")
    else:
        new = copy.deepcopy(doc)
        del new["mcpServers"][name]
        _write_desktop(new, report)
        report.fixed(f"Claude Desktop: removed MCP server `{name}` from {path}")
    return report


def uninstall_antigravity(*, name: str, apply: bool) -> Report:
    """Removes the whole agentbus plugin (setup puts only the bus server in it), unless it holds
    a different server than `name`. Setup's own copy of the plugin and the secret file stay with
    the saved state, like the other clients' secrets."""
    report = Report()
    if not _platform_ok(AGY, report):
        return report
    if shutil.which("agy") is None:
        report.ok(f"{AGY}: `agy` is not on PATH; nothing to remove")
        return report
    asked, info = agy_plugin(report)
    if not asked:
        return report
    if info is None:
        report.ok(f"{AGY}: no agentbus plugin installed")
    elif _agy_servers(info) is not None and installed_agy_entry(info, name) is None:
        report.ok(f"{AGY}: no MCP server `{name}` in the agentbus plugin; left it installed")
    elif not apply:
        report.plan(f"{AGY}: remove the agentbus plugin (agy plugin uninstall {PLUGIN_NAME})")
    else:
        ok, out, err = _agy(["plugin", "uninstall", PLUGIN_NAME])
        _, after = agy_plugin(Report())
        if ok and after is None:
            report.fixed(f"{AGY}: removed the agentbus plugin")
        else:
            report.error(f"{AGY}: `agy plugin uninstall {PLUGIN_NAME}` failed: {err or out}")
    return report


def forget_state(client: str, apply: bool, report: Report) -> None:
    path = state_path(client)
    extra = antigravity_dir() if client == "antigravity" else None
    if extra is not None and extra.exists():
        if not apply:
            report.plan(f"delete {extra} (the secret file and setup's copy of the plugin)")
        else:
            shutil.rmtree(extra)
            report.fixed(f"deleted {extra}")
    if not path.exists():
        return
    if not apply:
        report.plan(f"delete the saved installation state {path}")
    else:
        path.unlink()
        report.fixed(f"deleted the saved installation state {path}")
