"""`agentbus setup` / `agentbus uninstall`: convergent installs that repair half-finished or
stale states, and clean removal. Claude Code's CLI is replaced by a fake that edits
~/.claude.json the way `claude mcp add-json/remove -s user` do."""

import json
import os
import subprocess
import tomllib
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from agentbus.cli import install
from agentbus.cli import main as cli

runner = CliRunner()
SECRET = "kept-secret-0123456789abcdefghijklmnopqrstu"
SHIM = str(install.shim_path())


class FakeClaude:
    """`claude mcp add-json NAME JSON -s user` / `claude mcp remove NAME -s user`."""

    def __init__(self, home: Path) -> None:
        self.path = home / ".claude.json"
        self.calls: list[list[str]] = []
        self.fail_add = False

    def _load(self) -> dict:
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def run(self, cmd: list[str]) -> tuple[bool, str]:
        self.calls.append(cmd)
        assert cmd[:2] == ["claude", "mcp"] and cmd[-2:] == ["-s", "user"], cmd
        cfg = self._load()
        servers = cfg.setdefault("mcpServers", {})
        if cmd[2] == "add-json":
            if self.fail_add:
                return False, "simulated failure"
            if cmd[3] in servers:
                return False, f"MCP server {cmd[3]} already exists in user config"
            servers[cmd[3]] = json.loads(cmd[4])
        elif cmd[2] == "remove":
            if cmd[3] not in servers:
                return False, f"No user-scoped MCP server found with name: {cmd[3]}"
            del servers[cmd[3]]
        self.path.write_text(json.dumps(cfg))
        return True, ""

    def entry(self, name: str = "bus") -> dict | None:
        return self._load().get("mcpServers", {}).get(name)


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("PATH", f"{tmp_path / '.local/bin'}:/usr/bin:/bin")
    monkeypatch.delenv("BUS_URL", raising=False)
    monkeypatch.setattr(cli, "_interactive", lambda: False)
    return tmp_path


@pytest.fixture
def claude(home: Path, monkeypatch) -> FakeClaude:
    fake = FakeClaude(home)
    monkeypatch.setattr(install, "_run", fake.run)
    real_which = install.shutil.which
    monkeypatch.setattr(
        install.shutil,
        "which",
        lambda n, *a, **k: "/bin/claude" if n == "claude" else real_which(n),
    )
    return fake


def setup(*args: str, ok: bool = True):
    r = runner.invoke(cli.app, ["setup", *args])
    if ok:
        assert r.exit_code == 0, r.output
    return r


def entry(secret: str, *, url="http://127.0.0.1:8765", timeout="600", command=SHIM, **extra):
    env = {"BUS_URL": url, "BUS_SECRET": secret, "BUS_CLIENT_TIMEOUT_S": timeout} | extra
    return {"type": "stdio", "command": command, "args": [], "env": env}


def saved(home: Path, client: str) -> str:
    return json.loads((home / ".agentbus/clients" / f"{client}.json").read_text())["settings"][
        "secret"
    ]


# Claude Code


def test_claude_fresh_install_then_rerun_changes_nothing(home, claude):
    r = setup("claude")
    assert "[done] Claude Code: added MCP server `bus`" in r.output
    secret = claude.entry()["env"]["BUS_SECRET"]
    assert claude.entry() == entry(secret)
    assert saved(home, "claude") == secret
    assert (home / ".agentbus/clients/claude.json").stat().st_mode & 0o777 == 0o600
    assert os.access(home / ".local/bin/claude-bus", os.X_OK)
    calls = len(claude.calls)
    r = setup("claude")
    assert "[ok  ] Claude Code: MCP server `bus` is up to date" in r.output
    assert len(claude.calls) == calls  # nothing touched
    assert claude.entry()["env"]["BUS_SECRET"] == secret


def test_claude_dry_run_changes_nothing(home, claude):
    r = setup("claude", "--dry-run")
    assert "[todo] Claude Code: add MCP server `bus`" in r.output
    assert "dry run: nothing changed" in r.output
    assert claude.calls == [] and not (home / ".agentbus").exists()


def test_claude_repairs_a_moved_shim_and_keeps_the_secret(home, claude):
    old = entry(SECRET, command="/old/.venv/bin/bus-shim", timeout="900")
    claude.run(["claude", "mcp", "add-json", "bus", json.dumps(old), "-s", "user"])
    r = setup("claude")
    assert "command: '/old/.venv/bin/bus-shim' -> " in r.output
    assert claude.entry() == entry(SECRET, timeout="900")  # secret and timeout kept
    assert SECRET not in r.output  # never printed


def test_claude_lost_config_reuses_the_saved_secret(home, claude):
    setup("claude")
    secret = claude.entry()["env"]["BUS_SECRET"]
    claude.path.unlink()  # e.g. ~/.claude.json was reset
    r = setup("claude")
    assert "restoring the installation from" in r.output
    assert claude.entry()["env"]["BUS_SECRET"] == secret


def test_claude_entry_with_a_broken_secret_gets_a_new_one_with_a_warning(home, claude):
    claude.run(["claude", "mcp", "add-json", "bus", json.dumps(entry("short")), "-s", "user"])
    r = setup("claude")
    assert "no usable secret; generated a new one" in r.output
    assert len(claude.entry()["env"]["BUS_SECRET"]) >= 32


def test_claude_explicit_flags_win_over_the_installation(home, claude, monkeypatch):
    claude.run(["claude", "mcp", "add-json", "bus", json.dumps(entry(SECRET)), "-s", "user"])
    r = runner.invoke(cli.app, ["--url", "http://hub:9000/", "setup", "claude", "--timeout", "900"])
    assert r.exit_code == 0, r.output
    assert claude.entry() == entry(SECRET, url="http://hub:9000", timeout="900")
    monkeypatch.setenv("BUS_URL", "http://other:1")
    setup("claude")
    assert claude.entry()["env"]["BUS_URL"] == "http://other:1"


def test_claude_push_on_off_and_legacy_config(home, claude):
    launcher = home / ".local/bin/claude-bus"
    setup("claude", "--push")
    assert launcher.read_text() == install.launcher_script("bus", 600)
    assert os.access(launcher, os.X_OK)
    assert "BUS_PUSH" not in claude.entry()["env"]  # push lives in the launcher
    r = setup("claude")  # re-run without flags keeps notifications on
    assert "launcher" in r.output and launcher.exists()
    setup("claude", "--no-push")
    setup("claude")
    assert not launcher.exists()
    # an older setup put BUS_PUSH in the MCP config: moved into the launcher
    claude.run(["claude", "mcp", "remove", "bus", "-s", "user"])
    legacy = entry(SECRET, BUS_PUSH="claude")
    claude.run(["claude", "mcp", "add-json", "bus", json.dumps(legacy), "-s", "user"])
    r = setup("claude")
    assert "remove env BUS_PUSH" in r.output
    assert claude.entry() == entry(SECRET) and launcher.exists()


def test_claude_never_overwrites_someone_elses_launcher(home, claude):
    launcher = home / ".local/bin/claude-bus"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\necho mine\n")
    r = setup("claude", "--push")
    assert "wasn't written by setup; not touching it" in r.output
    assert launcher.read_text() == "#!/bin/sh\necho mine\n"
    setup("claude", "--no-push")
    assert launcher.exists()


def test_claude_repairs_a_stale_launcher(home, claude):
    setup("claude", "--push")
    launcher = home / ".local/bin/claude-bus"
    launcher.write_text(install.launcher_script("bus", 60))  # ours, but outdated
    launcher.chmod(0o644)
    r = setup("claude")
    assert "updated launcher" in r.output
    assert launcher.read_text() == install.launcher_script("bus", 600)
    assert os.access(launcher, os.X_OK)


def test_claude_interrupted_reinstall_heals_on_rerun(home, claude):
    old = entry(SECRET, timeout="60")
    claude.run(["claude", "mcp", "add-json", "bus", json.dumps(old), "-s", "user"])
    claude.fail_add = True  # remove succeeds, add fails: the entry is now missing
    r = setup("claude", "--timeout", "600", ok=False)
    assert r.exit_code == 1 and "Re-run setup" in r.output
    assert claude.entry() is None
    claude.fail_add = False
    r = setup("claude", "--timeout", "600")
    assert "completing the interrupted setup" in r.output  # saved before the half-finished attempt
    assert claude.entry() == entry(SECRET)


def test_claude_without_the_claude_cli(home, claude, monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda n, *a, **k: None)
    r = setup("claude", ok=False)
    assert r.exit_code == 1
    assert "`claude` is not on PATH" in r.output and "re-run `agentbus setup claude`" in r.output


def test_claude_unreadable_config_is_left_alone(home, claude):
    claude.path.write_text("{ not json")
    r = setup("claude", ok=False)
    assert r.exit_code == 1 and "can't read" in r.output
    assert claude.path.read_text() == "{ not json" and claude.calls == []


def test_claude_warns_about_a_project_local_entry(home, claude):
    claude.path.write_text(json.dumps({"projects": {"/w/proj": {"mcpServers": {"bus": {}}}}}))
    r = setup("claude")
    assert "project-local `bus` server in /w/proj overrides" in r.output
    assert "claude mcp remove bus -s local" in r.output


def test_missing_shim_is_reported(home, claude, monkeypatch):
    monkeypatch.setattr(install, "shim_path", lambda: home / "nope" / "bus-shim")
    r = setup("claude", ok=False)
    assert "the bus shim isn't installed" in r.output and "uv sync" in r.output
    assert claude.calls == []


@pytest.mark.parametrize("interactive", [False, True])
def test_fresh_setup_enables_push_when_clients_join(claude, tmp_path, monkeypatch, interactive):
    from tests.hubproc import running_hub

    monkeypatch.setattr(cli, "_interactive", lambda: interactive)
    monkeypatch.setattr(cli, "_client_version", lambda command: None)
    with running_hub(tmp_path / "hub") as hub:
        for client in ("claude", "codex"):
            r = runner.invoke(cli.app, ["--url", hub.url, "setup", client])
            assert r.exit_code == 0, r.output
        r = runner.invoke(cli.app, ["--url", hub.url, "--token", "t", "doctor", "--live"])
        assert r.exit_code == 0, r.output
        for label, mode in (("Claude Code", "claude"), ("Codex", "codex")):
            assert f"[ok  ] {label} live: join as doctor/doctor-" in r.output
            assert f"(notifications: {mode})" in r.output
            assert f"[ok  ] {label} live: message delivered" in r.output


# Codex


def codex_cfg(home: Path) -> Path:
    return home / ".codex" / "config.toml"


def test_codex_fresh_install_then_rerun_changes_nothing(home):
    r = setup("codex")
    assert "[done] Codex: added [mcp_servers.bus]" in r.output
    doc = tomllib.loads(codex_cfg(home).read_text())
    secret = doc["mcp_servers"]["bus"]["env"]["BUS_SECRET"]
    assert saved(home, "codex") == secret
    before = codex_cfg(home).read_text()
    r = setup("codex")
    assert "is up to date" in r.output and codex_cfg(home).read_text() == before
    assert not list(codex_cfg(home).parent.glob("config.toml.bak-*"))


def test_codex_repairs_a_stale_table_and_keeps_everything_else(home):
    codex_cfg(home).parent.mkdir()
    codex_cfg(home).write_text(
        'model = "gpt"\n\n'
        '[mcp_servers.other]\ncommand = "x"\n\n'
        '[mcp_servers.bus]\ncommand = "/old/bus-shim"\ntool_timeout_sec = 60\n\n'
        f'[mcp_servers.bus.env]\nBUS_SECRET = "{SECRET}"\nBUS_PUSH = "codex"\n\n'
        '[profiles.fast]\nmodel = "mini"\n'
    )
    r = setup("codex")
    assert "[done] Codex: updated [mcp_servers.bus]" in r.output and "Backed up" in r.output
    doc = tomllib.loads(codex_cfg(home).read_text())
    assert doc["model"] == "gpt" and doc["profiles"] == {"fast": {"model": "mini"}}
    assert doc["mcp_servers"]["other"] == {"command": "x"}
    bus = doc["mcp_servers"]["bus"]
    assert bus["command"] == SHIM and bus["tool_timeout_sec"] == 600
    assert bus["env"]["BUS_SECRET"] == SECRET and bus["env"]["BUS_PUSH"] == "codex"  # kept


@pytest.mark.parametrize(
    "content",
    [
        'mcp_servers = { bus = { command = "x" } }\n',  # inline table: can't edit textually
        "[mcp_servers.bus\ncommand = \n",  # not TOML at all
    ],
)
def test_codex_files_it_cant_edit_safely_are_left_alone(home, content):
    codex_cfg(home).parent.mkdir()
    codex_cfg(home).write_text(content)
    r = setup("codex", ok=False)
    assert r.exit_code == 1 and "not touching it" in r.output
    assert codex_cfg(home).read_text() == content


def test_codex_push_flag(home):
    setup("codex", "--push")
    env = tomllib.loads(codex_cfg(home).read_text())["mcp_servers"]["bus"]["env"]
    assert env["BUS_PUSH"] == "codex"
    setup("codex", "--no-push")
    setup("codex")
    env = tomllib.loads(codex_cfg(home).read_text())["mcp_servers"]["bus"]["env"]
    assert "BUS_PUSH" not in env


# uninstall


def test_uninstall_both_then_reinstall_resumes_the_same_secrets(home, claude):
    setup("claude", "--push")
    setup("codex")
    claude_secret = claude.entry()["env"]["BUS_SECRET"]
    codex_cfg(home).write_text('model = "gpt"\n\n' + codex_cfg(home).read_text())
    r = runner.invoke(cli.app, ["uninstall"])
    assert r.exit_code == 0, r.output
    assert "removed MCP server `bus`" in r.output and "removed launcher" in r.output
    assert "removed [mcp_servers.bus]" in r.output
    assert claude.entry() is None and not (home / ".local/bin/claude-bus").exists()
    assert tomllib.loads(codex_cfg(home).read_text()) == {"model": "gpt"}
    r = runner.invoke(cli.app, ["uninstall"])  # again: nothing left, still fine
    assert r.exit_code == 0 and "[done]" not in r.output
    setup("claude")
    assert claude.entry()["env"]["BUS_SECRET"] == claude_secret


def test_uninstall_one_client_dry_run_and_forget_secret(home, claude):
    setup("claude")
    setup("codex")
    r = runner.invoke(cli.app, ["uninstall", "codex", "--dry-run"])
    assert "[todo] Codex: remove [mcp_servers.bus]" in r.output and "dry run" in r.output
    assert "bus" in tomllib.loads(codex_cfg(home).read_text())["mcp_servers"]
    r = runner.invoke(cli.app, ["uninstall", "codex", "--forget-secret"])
    assert r.exit_code == 0, r.output
    assert not (home / ".agentbus/clients/codex.json").exists()
    assert (home / ".agentbus/clients/claude.json").exists() and claude.entry() is not None
    r = runner.invoke(cli.app, ["uninstall", "vscode"])
    assert r.exit_code == 1 and "unknown client" in r.output


def test_uninstall_leaves_foreign_launcher(home, claude):
    launcher = home / ".local/bin/claude-bus"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\necho mine\n")
    r = runner.invoke(cli.app, ["uninstall", "claude"])
    assert "wasn't written by setup; leaving it" in r.output and launcher.exists()


# the launcher itself


@pytest.mark.parametrize(
    ("inherited", "expected"),
    [(None, "600000"), ("100", "600000"), ("900000", "900000"), ("abc", "600000")],
)
@pytest.mark.parametrize("direct", [None, "0", "1"])
def test_launcher_runs_claude_with_push_and_a_sufficient_timeout(
    tmp_path, inherited, expected, direct
):
    script = tmp_path / "claude-bus"
    script.write_text(install.launcher_script("bus", 600))
    script.chmod(0o755)
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text(
        '#!/bin/sh\necho "$BUS_PUSH|$MCP_TOOL_TIMEOUT|'
        '$CLAUDE_CODE_DISABLE_AGENT_VIEW|$BUS_CLAUDE_DIRECT|$*"\n'
    )
    fake.chmod(0o755)
    env = {"PATH": f"{fake.parent}:/usr/bin:/bin"}
    if inherited is not None:
        env["MCP_TOOL_TIMEOUT"] = inherited
    if direct is not None:
        env["BUS_CLAUDE_DIRECT"] = direct
    out = subprocess.run([script, "--continue"], env=env, capture_output=True, text=True)
    approval = " --allowedTools=mcp__bus__confirm_delivery" if direct == "1" else ""
    # agent view off: moving the session to the background would drop the channels flag
    assert out.stdout.strip() == (
        f"claude|{expected}|1|{direct or '0'}|--dangerously-load-development-channels server:bus"
        f"{approval} --continue"
    )


def test_codex_repair_keeps_tool_approvals_and_extra_settings(home):
    """Found on the real machine: Codex writes per-tool approvals into our table."""
    codex_cfg(home).parent.mkdir()
    codex_cfg(home).write_text(
        "[mcp_servers.bus]\n"
        'command = "/old/bus-shim"\n'
        f'env = {{ BUS_URL = "http://127.0.0.1:8765", BUS_SECRET = "{SECRET}", '
        'BUS_CLIENT_TIMEOUT_S = "600", BUS_HEARTBEAT_S = "10" }\n'
        "startup_timeout_sec = 20\ntool_timeout_sec = 600\nenabled = true\n\n"
        '[mcp_servers.bus.tools.read]\napproval_mode = "approve"\n\n'
        '[mcp_servers.bus.tools."odd name"]\napproval_mode = "approve"\n'
    )
    r = setup("codex")
    assert "[done] Codex: updated [mcp_servers.bus] in " in r.output
    assert ": command: '/old/bus-shim' -> " in r.output
    bus = tomllib.loads(codex_cfg(home).read_text())["mcp_servers"]["bus"]
    assert bus["command"] == SHIM and bus["enabled"] is True
    assert bus["env"]["BUS_HEARTBEAT_S"] == "10" and bus["env"]["BUS_SECRET"] == SECRET
    assert bus["tools"] == {
        "read": {"approval_mode": "approve"},
        "odd name": {"approval_mode": "approve"},
    }
    r = setup("codex")
    assert "is up to date" in r.output


def test_claude_repair_keeps_extra_env(home, claude):
    old = entry(SECRET, command="/old/bus-shim", BUS_HEARTBEAT_S="10")
    claude.run(["claude", "mcp", "add-json", "bus", json.dumps(old), "-s", "user"])
    setup("claude")
    assert claude.entry() == entry(SECRET, BUS_HEARTBEAT_S="10")


# no secrets in output; odd but valid TOML


def test_errors_never_print_the_secret(home, claude, monkeypatch):
    stale = entry(SECRET, command="/old/bus-shim")  # something to change
    claude.run(["claude", "mcp", "add-json", "bus", json.dumps(stale), "-s", "user"])
    monkeypatch.setattr(install.shutil, "which", lambda n, *a, **k: None)
    r = setup("claude", ok=False)
    assert "not on PATH" in r.output and SECRET not in r.output
    codex_cfg(home).parent.mkdir()
    codex_cfg(home).write_text('mcp_servers = { bus = { command = "x" } }\n')
    r = setup("codex", "--secret", SECRET, ok=False)
    assert "Replace any [mcp_servers.bus] by hand" in r.output and SECRET not in r.output
    assert "<the secret in " in r.output


def test_claude_cli_output_is_redacted(home, claude):
    claude.fail_add = True
    real = claude.run

    def echoing(cmd):
        ok, out = real(cmd)
        return ok, out if ok else f"error adding {cmd[4]}"  # a CLI echoing its input back

    install._run = echoing
    r = setup("claude", "--secret", SECRET, ok=False)
    assert "failed (" in r.output and SECRET not in r.output


def test_codex_handles_dates_arrays_of_tables_and_multiline_strings(home):
    codex_cfg(home).parent.mkdir()
    original = (
        "last_used = 2026-10-04T00:00:00Z\n"
        "day = 2026-10-04\n\n"
        "[mcp_servers.bus]\n"
        'command = "old"\n'
        "since = 2026-10-01T12:00:00Z\n"
        'notes = """\n[mcp_servers.fake]\nnot a header\n"""\n\n'
        "[[other]]\nx = 1\n\n"
        "[[other]]\nx = 2\n\n"
        "[profiles.p]\n"
        "prompt = '''\n[mcp_servers.bus]\nstill text\n'''\n"
    )
    codex_cfg(home).write_text(original)
    r = setup("codex", "--secret", SECRET)
    assert "updated [mcp_servers.bus]" in r.output, r.output
    doc = tomllib.loads(codex_cfg(home).read_text())
    before = tomllib.loads(original)
    assert doc["other"] == [{"x": 1}, {"x": 2}] and doc["profiles"] == before["profiles"]
    assert doc["last_used"] == before["last_used"] and doc["day"] == before["day"]
    bus = doc["mcp_servers"]["bus"]
    assert bus["since"] == before["mcp_servers"]["bus"]["since"]  # kept, as a datetime
    assert bus["notes"] == "[mcp_servers.fake]\nnot a header\n" and bus["command"] == SHIM
    r = runner.invoke(cli.app, ["uninstall", "codex"])
    assert r.exit_code == 0, r.output
    doc = tomllib.loads(codex_cfg(home).read_text())
    assert "mcp_servers" not in doc and doc["other"] == [{"x": 1}, {"x": 2}]


# interrupted repairs keep everything; permissions; odd keys; transports


def test_existing_pull_only_configs_stay_pull_only_without_saved_state(home, claude):
    claude.run(["claude", "mcp", "add-json", "bus", json.dumps(entry(SECRET)), "-s", "user"])
    codex_cfg(home).parent.mkdir()
    codex_cfg(home).write_text(
        f"[mcp_servers.bus]\ncommand = {json.dumps(SHIM)}\n"
        f'[mcp_servers.bus.env]\nBUS_SECRET = "{SECRET}"\n'
    )
    for client in ("claude", "codex"):
        assert not install.state_path(client).exists()
        setup(client)
        assert install.load_state(client)["settings"]["push"] is False
    assert not (home / ".local/bin/claude-bus").exists()
    assert "BUS_PUSH" not in claude.entry()["env"]
    assert "BUS_PUSH" not in tomllib.loads(codex_cfg(home).read_text())["mcp_servers"]["bus"]["env"]


def test_interrupted_repair_restores_every_setting(home, claude):
    """Remove succeeds, add fails; the next plain run must restore URL, timeout, push and extra
    env, not just the secret."""
    old = entry(SECRET, url="http://remote:9", timeout="900", BUS_PUSH="claude", EXTRA="1")
    old["command"] = "/old/bus-shim"
    claude.run(["claude", "mcp", "add-json", "bus", json.dumps(old), "-s", "user"])
    claude.fail_add = True
    setup("claude", ok=False)
    assert claude.entry() is None
    claude.fail_add = False
    r = setup("claude")
    assert "completing the interrupted setup" in r.output
    assert claude.entry() == entry(SECRET, url="http://remote:9", timeout="900", EXTRA="1")
    assert install.launcher_script("bus", 900) == (home / ".local/bin/claude-bus").read_text()


def test_owned_launcher_keeps_notifications_on_when_the_entry_is_missing(home, claude):
    setup("claude", "--push")
    claude.run(["claude", "mcp", "remove", "bus", "-s", "user"])
    (home / ".agentbus/clients/claude.json").unlink()  # nothing saved either
    setup("claude")
    assert (home / ".local/bin/claude-bus").exists()


def test_secret_with_surrounding_space_round_trips_exactly(home, claude):
    odd = " " + SECRET + " "
    claude.run(["claude", "mcp", "add-json", "bus", json.dumps(entry(odd)), "-s", "user"])
    setup("claude")
    claude.path.unlink()
    setup("claude")
    assert claude.entry()["env"]["BUS_SECRET"] == odd  # restored byte for byte
    r = setup("claude", "--secret", odd, ok=False)  # but never accepted as a new secret
    assert "must not contain spaces" in r.output


def test_files_keep_private_permissions(home, claude):
    cfg = codex_cfg(home)
    cfg.parent.mkdir()
    cfg.write_text('model = "gpt"\n')
    cfg.chmod(0o600)
    old_umask = os.umask(0o022)
    try:
        setup("codex")
    finally:
        os.umask(old_umask)
    assert cfg.stat().st_mode & 0o777 == 0o600
    backups = list(cfg.parent.glob("config.toml.bak-*"))
    assert backups and all(b.stat().st_mode & 0o777 == 0o600 for b in backups)
    state = home / ".agentbus/clients/codex.json"
    state.chmod(0o644)  # loosened by someone
    setup("codex")
    assert state.stat().st_mode & 0o777 == 0o600
    assert (home / ".agentbus/clients").stat().st_mode & 0o777 == 0o700


def test_codex_header_with_escaped_quoted_key(home):
    cfg = codex_cfg(home)
    cfg.parent.mkdir()
    cfg.write_text(
        '[mcp_servers."\\u0062us"]\ncommand = "old"\n\n[mcp_servers."a]b#c"]\ncommand = "x"\n'
    )
    r = setup("codex")
    assert "updated [mcp_servers.bus]" in r.output, r.output
    doc = tomllib.loads(cfg.read_text())
    assert doc["mcp_servers"]["a]b#c"] == {"command": "x"}
    assert doc["mcp_servers"]["bus"]["command"] == SHIM


def test_stale_transport_keys_are_replaced(home, claude):
    cfg = codex_cfg(home)
    cfg.parent.mkdir()
    cfg.write_text(
        '[mcp_servers.bus]\nurl = "http://127.0.0.1:1/mcp"\nbearer_token_env_var = "T"\n'
        'args = ["--x"]\nenabled = true\n'
    )
    setup("codex")
    bus = tomllib.loads(cfg.read_text())["mcp_servers"]["bus"]
    assert {"url", "bearer_token_env_var", "args"}.isdisjoint(bus)
    assert bus["enabled"] is True and bus["command"] == SHIM
    http = {"type": "http", "url": "http://x/mcp", "headers": {"A": "b"}, "env": {}}
    claude.run(["claude", "mcp", "add-json", "bus", json.dumps(http), "-s", "user"])
    setup("claude", "--secret", SECRET)
    assert claude.entry() == entry(SECRET)


def test_malformed_settings_do_not_crash(home, claude):
    bad = entry(SECRET, timeout="inf")
    claude.path.write_text(json.dumps({"mcpServers": {"bus": bad}, "projects": ["oops"]}))
    setup("claude")
    assert claude.entry()["env"]["BUS_CLIENT_TIMEOUT_S"] == "600"


def test_quotes_in_comments_and_strings_dont_confuse_the_scanner(home):
    cfg = codex_cfg(home)
    cfg.parent.mkdir()
    original = (
        '# a comment about """ delimiters\n'
        'x = \'not # a comment, not """ a delimiter\'\n'
        'y = "escaped \\" quote and \\"\\"\\" more"\n'
        "z = '''literal with \"\"\" inside'''\n"
        "[mcp_servers.bus]\n"
        'command = "old"  # trailing """ comment\n\n'
        "[mcp_servers.other]\n"
        'command = "keep"\n'
    )
    cfg.write_text(original)
    r = setup("codex")
    assert "updated [mcp_servers.bus]" in r.output, r.output
    doc, before = tomllib.loads(cfg.read_text()), tomllib.loads(original)
    assert doc["mcp_servers"]["other"] == {"command": "keep"}
    assert {k: doc[k] for k in "xyz"} == {k: before[k] for k in "xyz"}


def test_secrets_with_quotes_are_redacted_in_every_encoding(home, claude):
    quoted = 'fixture-with-"quote-and\\backslash-é' + "x" * 32
    cfg = codex_cfg(home)
    cfg.parent.mkdir()
    cfg.write_text('mcp_servers = { bus = { command = "x" } }\n')
    r = setup("codex", "--secret", quoted, ok=False)
    for form in (quoted, json.dumps(quoted)[1:-1], json.dumps(quoted, ensure_ascii=False)[1:-1]):
        assert form not in r.output
    claude.fail_add = True
    real = claude.run
    install._run = lambda cmd: (
        (False, f"bad input: {cmd[4]}") if cmd[2] == "add-json" else real(cmd)
    )
    r = setup("claude", "--secret", quoted, ok=False)
    assert "failed (bad input" in r.output
    for form in (quoted, json.dumps(quoted)[1:-1]):
        assert form not in r.output


@pytest.mark.parametrize(("first", "launcher_after"), [("--push", True), ("--no-push", False)])
def test_interrupted_before_launcher_sync_keeps_the_push_choice(
    home, claude, monkeypatch, first, launcher_after
):
    """The entry is updated, then the run dies before the launcher step. A plain retry
    must finish that run's plan, not read the half-done state as the new intent."""
    launcher = home / ".local/bin/claude-bus"
    setup("claude", "--no-push" if first == "--push" else "--push")  # the opposite, completed
    real = install._sync_launcher

    def crash(*a, **k):
        raise KeyboardInterrupt  # e.g. Ctrl-C

    monkeypatch.setattr(install, "_sync_launcher", crash)
    r = runner.invoke(cli.app, ["setup", "claude", first, "--timeout", "900"])
    assert r.exit_code != 0
    monkeypatch.setattr(install, "_sync_launcher", real)
    r = setup("claude")
    assert "completing the interrupted setup" in r.output
    assert launcher.exists() is launcher_after
    assert claude.entry()["env"]["BUS_CLIENT_TIMEOUT_S"] == "900"
    r = setup("claude")  # now complete: nothing left to do
    assert "completing" not in r.output and "[done]" not in r.output


def test_after_a_completed_run_manual_edits_win(home, claude):
    setup("claude")
    edited = claude.entry()
    edited["env"]["BUS_URL"] = "http://edited:1"
    claude.run(["claude", "mcp", "remove", "bus", "-s", "user"])
    claude.run(["claude", "mcp", "add-json", "bus", json.dumps(edited), "-s", "user"])
    r = setup("claude")
    assert "is up to date" in r.output and claude.entry()["env"]["BUS_URL"] == "http://edited:1"


# doctor --live


def _saved_plan(home: Path, url: str, *, push: bool = False, timeout: str = "600") -> None:
    secret = "live-secret-0123456789abcdefghijklmnopqrst"
    entry_ = {
        "type": "stdio",
        "command": SHIM,
        "args": [],
        "env": {"BUS_URL": url, "BUS_SECRET": secret, "BUS_CLIENT_TIMEOUT_S": timeout},
    }
    state = {
        "version": 1,
        "complete": True,
        "config": entry_,
        "settings": {"url": url, "secret": secret, "timeout_s": int(timeout), "push": push},
    }
    path = home / ".agentbus" / "clients" / "claude.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state))


@pytest.mark.parametrize("push", [False, True])
def test_doctor_live_runs_the_installed_shim_end_to_end(home, tmp_path, monkeypatch, push):
    from tests.hubproc import running_hub

    monkeypatch.setattr(cli, "_client_version", lambda command: None)
    with running_hub(tmp_path / "hub") as hub:
        _saved_plan(home, hub.url, push=push)
        r = runner.invoke(cli.app, ["--url", hub.url, "--token", "t", "doctor", "--live"])
        out = r.output
        assert "[ok  ] Claude Code live: handshake" in out, out
        assert ("server/discover refused for channels" in out) is push
        mode = "claude" if push else "off"
        assert (
            "[ok  ] Claude Code live: join as doctor/doctor-" in out
            and f"(notifications: {mode})" in out
        )
        assert "[ok  ] Claude Code live: message delivered" in out
        assert "[ok  ] Claude Code live: waits up to 540s" in out  # min(600, hub cap 540, 585)
        assert "[ok  ] Claude Code live: delivery acked" in out
        assert "[ok  ] Claude Code live: session ended on SIGTERM" in out
        assert "Codex live: no saved installation" in out
        assert "live-secret" not in out
        agents = httpx.get(f"{hub.url}/v1/admin/agents", params={"group": "doctor"},
                           headers={"Authorization": "Bearer t"}).json()  # fmt: skip
        assert [a["name"] for a in agents if a["name"].startswith("doctor-")] == []  # retired


def test_doctor_live_flags_an_unconfigured_client_timeout(home, tmp_path, monkeypatch):
    from tests.hubproc import running_hub

    monkeypatch.setattr(cli, "_client_version", lambda command: None)
    with running_hub(tmp_path / "hub") as hub:
        _saved_plan(home, hub.url, timeout="60")
        r = runner.invoke(cli.app, ["--url", hub.url, "--token", "t", "doctor", "--live"])
        assert "[warn] Claude Code live: waits capped at 45s by the client tool timeout" in r.output


def test_doctor_reports_client_versions(home, monkeypatch):
    monkeypatch.setattr(
        cli,
        "_client_version",
        lambda c: {"claude": "2.1.285", "codex": "0.161.0", "agy": "1.5.27"}[c],
    )
    r = runner.invoke(cli.app, ["--url", "http://127.0.0.1:1", "doctor"])
    assert "[ok  ] Claude Code 2.1.285 (client behavior verified 2026-10-05)" in r.output
    assert "[warn] Codex 0.161.0: client behavior was verified against 0.160.0" in r.output
    assert "[ok  ] Antigravity CLI 1.5.27 (client behavior verified 2026-12-09)" in r.output
    assert "docs/client-behavior.md" in r.output


def test_doctor_live_never_retires_an_identity_it_did_not_join(home, tmp_path, monkeypatch):
    """A scratch-name collision (here forced) must leave the other identity alone."""
    from agentbus.cli import live as live_check
    from agentbus.proof import compute_proof
    from tests.hubproc import running_hub

    monkeypatch.setattr(cli, "_client_version", lambda command: None)
    monkeypatch.setattr(live_check.secrets, "token_hex", lambda n: "deadbeef")
    with running_hub(tmp_path / "hub") as hub:
        _saved_plan(home, hub.url)
        proof = compute_proof(
            "someone-else-0123456789abcdefghijklmnopq", "doctor", "doctor-deadbeef"
        )
        body = {"group": "doctor", "name": "doctor-deadbeef", "proof": proof}
        victim = httpx.post(f"{hub.url}/v1/join", json=body).json()["session_token"]
        r = runner.invoke(cli.app, ["--url", hub.url, "--token", "t", "doctor", "--live"])
        assert (
            r.exit_code == 1
            and "[FAIL] Claude Code live: join as doctor/doctor-deadbeef" in r.output
        )
        hb = httpx.post(f"{hub.url}/v1/heartbeat", headers={"Authorization": f"Bearer {victim}"})
        assert hb.status_code == 200  # still alive, not retired


def test_doctor_live_reports_startup_and_plan_problems(home, tmp_path, monkeypatch):
    from tests.hubproc import running_hub

    monkeypatch.setattr(cli, "_client_version", lambda command: None)
    with running_hub(tmp_path / "hub") as hub:
        _saved_plan(home, hub.url)
        path = home / ".agentbus/clients/claude.json"
        state = json.loads(path.read_text())
        state["config"]["command"] = str(tmp_path / "missing" / "bus-shim")
        path.write_text(json.dumps(state))
        r = runner.invoke(cli.app, ["--url", hub.url, "--token", "t", "doctor", "--live"])
        assert r.exit_code == 1 and "[FAIL] Claude Code live: can't start the shim" in r.output
        assert "Codex live: no saved installation" in r.output  # the other client still checked
        state["config"] = 123  # malformed
        path.write_text(json.dumps(state))
        r = runner.invoke(cli.app, ["--url", hub.url, "--token", "t", "doctor", "--live"])
        assert "[FAIL] Claude Code live: the saved installation can't be read" in r.output
        # a rejected admin token: --live is skipped, the rest is still reported
        _saved_plan(home, hub.url)
        r = runner.invoke(cli.app, ["--url", hub.url, "--token", "wrong", "doctor", "--live"])
        assert (
            "admin token rejected" in r.output
            and "live: skipped, the admin token was rejected" in r.output
        )
        assert "live-secret" not in r.output


def test_doctor_live_reports_losing_the_hub_mid_probe(home, tmp_path):
    from agentbus.cli import live as live_check
    from tests.hubproc import running_hub

    with running_hub(tmp_path / "hub") as hub:
        _saved_plan(home, hub.url)

        def admin(method, path, **kw):
            if path == "/v1/admin/messages":
                raise httpx.ConnectError("hub went away")
            r = httpx.request(
                method, f"{hub.url}{path}", headers={"Authorization": "Bearer t"}, **kw
            )
            r.raise_for_status()
            return r

        out = live_check.run("claude", hub.url, admin, 540)
    assert (False, "Claude Code live: lost the hub (ConnectError)") in out


@pytest.mark.parametrize("bad", ["command", "env"])
def test_doctor_live_reports_a_plan_that_cannot_be_launched(home, bad):
    """Popen raises ValueError for a NUL in the command or environment."""
    from agentbus.cli import live as live_check

    _saved_plan(home, "http://127.0.0.1:1")
    path = home / ".agentbus/clients/claude.json"
    state = json.loads(path.read_text())
    if bad == "command":
        state["config"]["command"] = "bad\x00command"
    else:
        state["config"]["command"] = "/bin/true"
        state["config"]["env"]["BUS_SECRET"] = "dummy-secret\x00suffix"
    path.write_text(json.dumps(state))
    out = live_check.run("claude", "http://127.0.0.1:1", lambda *a, **k: None, 540)
    assert len(out) == 1 and out[0][0] is False and "can't start the shim" in out[0][1]
    assert "ValueError" in out[0][1] and "dummy-secret" not in out[0][1]


# Claude Desktop


@pytest.fixture
def roots(home: Path) -> Path:
    d = home / "shared"
    d.mkdir()
    return d


def desktop_cfg() -> Path:
    return install.desktop_config_path()


def desktop_entry(name: str = "bus") -> dict | None:
    return json.loads(desktop_cfg().read_text()).get("mcpServers", {}).get(name)


def test_desktop_config_path_per_platform(home, monkeypatch):
    monkeypatch.setattr(install.sys, "platform", "darwin")
    assert install.desktop_config_path() == (
        home / "Library/Application Support/Claude/claude_desktop_config.json"
    )
    monkeypatch.setattr(install.sys, "platform", "linux")
    assert install.desktop_config_path() == home / ".config/Claude/claude_desktop_config.json"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    assert install.desktop_config_path() == home / "xdg/Claude/claude_desktop_config.json"


def test_desktop_refuses_windows(home, roots, monkeypatch):
    """The shim is bus-shim.exe there and writes use POSIX modes; deferred."""
    monkeypatch.setattr(install.sys, "platform", "win32")
    r = setup("desktop", "--file-roots", str(roots), ok=False)
    assert r.exit_code == 1 and "Windows isn't supported yet" in r.output
    assert not (home / ".agentbus").exists()
    r = runner.invoke(cli.app, ["uninstall", "desktop"])
    assert r.exit_code == 1 and "Windows isn't supported yet" in r.output


def test_desktop_fresh_install_then_rerun_changes_nothing(home, roots):
    r = setup("desktop", "--file-roots", str(roots))
    assert "[done] Claude Desktop: added MCP server `bus`" in r.output, r.output
    assert "Restart Claude Desktop" in r.output
    e = desktop_entry()
    secret = e["env"]["BUS_SECRET"]
    assert e == {
        "command": SHIM,
        "args": [],
        "env": {
            "BUS_URL": "http://127.0.0.1:8765",
            "BUS_SECRET": secret,
            "BUS_CLIENT_TIMEOUT_S": "60",
            "BUS_FILE_ROOTS": str(roots.resolve()),
        },
    }
    assert saved(home, "desktop") == secret
    assert desktop_cfg().stat().st_mode & 0o777 == 0o600  # new file: it holds the secret
    assert secret not in r.output
    before = desktop_cfg().read_text()
    r = setup("desktop")  # the saved roots are kept
    assert "[ok  ] Claude Desktop: MCP server `bus` is up to date" in r.output, r.output
    assert desktop_cfg().read_text() == before


def test_desktop_repair_keeps_other_servers_and_unknown_keys(home, roots):
    desktop_cfg().parent.mkdir(parents=True)
    desktop_cfg().write_text(json.dumps({
        "globalShortcut": "Ctrl+Space",
        "mcpServers": {
            "other": {"command": "x", "args": ["--y"]},
            "bus": {"command": "/old/bus-shim", "args": [], "env": {
                "BUS_SECRET": SECRET, "BUS_CLIENT_TIMEOUT_S": "90", "MINE": "1",
                "BUS_FILE_ROOTS": str(roots),
            }},
        },
    }))  # fmt: skip
    desktop_cfg().chmod(0o644)
    r = setup("desktop")
    assert "[done] Claude Desktop: updated MCP server `bus`" in r.output, r.output
    assert "Backed up" in r.output and SECRET not in r.output
    cfg = json.loads(desktop_cfg().read_text())
    assert cfg["globalShortcut"] == "Ctrl+Space"
    assert cfg["mcpServers"]["other"] == {"command": "x", "args": ["--y"]}
    env = cfg["mcpServers"]["bus"]["env"]
    assert cfg["mcpServers"]["bus"]["command"] == SHIM
    assert env["BUS_SECRET"] == SECRET and env["BUS_CLIENT_TIMEOUT_S"] == "90"  # kept
    assert env["MINE"] == "1" and env["BUS_FILE_ROOTS"] == str(roots.resolve())
    assert desktop_cfg().stat().st_mode & 0o777 == 0o644  # the file's own permissions kept


def test_desktop_requires_and_validates_file_roots(home, roots):
    r = setup("desktop", ok=False)
    assert r.exit_code == 1 and "--file-roots" in r.output
    assert not desktop_cfg().exists() and not (home / ".agentbus").exists()
    r = setup("desktop", "--file-roots", f"{roots}:{home / 'missing'}", ok=False)
    assert r.exit_code == 1 and "missing" in r.output and "not a directory" in r.output
    assert not desktop_cfg().exists()
    other = home / "other"
    other.mkdir()
    setup("desktop", "--file-roots", f"{roots}{os.pathsep}~/other")
    assert desktop_entry()["env"]["BUS_FILE_ROOTS"] == f"{roots.resolve()}:{other.resolve()}"
    setup("desktop", "--file-roots", str(other))  # the flag replaces the saved value
    assert desktop_entry()["env"]["BUS_FILE_ROOTS"] == str(other.resolve())


def test_desktop_rejects_push(home, roots):
    r = setup("desktop", "--file-roots", str(roots), "--push", ok=False)
    assert r.exit_code != 0 and "no notification mechanism" in r.output
    assert not desktop_cfg().exists()


def test_desktop_timeout_flag(home, roots):
    setup("desktop", "--file-roots", str(roots), "--timeout", "300")
    assert desktop_entry()["env"]["BUS_CLIENT_TIMEOUT_S"] == "300"
    setup("desktop")
    assert desktop_entry()["env"]["BUS_CLIENT_TIMEOUT_S"] == "300"  # kept


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[1, 2]",
        '{"mcpServers": []}',
        '{"mcpServers": {"bus": 3}}',
        '{"mcpServers": {"bus": null}}',  # present, so not "absent"
    ],
)
def test_desktop_files_it_cant_edit_safely_are_left_alone(home, roots, content):
    desktop_cfg().parent.mkdir(parents=True)
    desktop_cfg().write_text(content)
    r = setup("desktop", "--file-roots", str(roots), ok=False)
    assert r.exit_code == 1 and "not touching it" in r.output, r.output
    assert desktop_cfg().read_text() == content
    assert not (home / ".agentbus").exists()  # refused before any state is saved


def test_desktop_dry_run_writes_nothing(home, roots):
    r = setup("desktop", "--file-roots", str(roots), "--dry-run")
    assert "[todo] Claude Desktop: add MCP server `bus`" in r.output
    assert "dry run: nothing changed" in r.output
    assert not desktop_cfg().exists() and not (home / ".agentbus").exists()


def test_desktop_lost_config_and_interrupted_run_are_restored(home, roots, monkeypatch):
    setup("desktop", "--file-roots", str(roots))
    secret = desktop_entry()["env"]["BUS_SECRET"]
    desktop_cfg().unlink()
    r = setup("desktop")
    assert "restoring the installation from" in r.output
    assert desktop_entry()["env"]["BUS_SECRET"] == secret
    # interrupted after saving the plan, before the config was written
    real = install._write_desktop

    def boom(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(install, "_write_desktop", boom)
    with pytest.raises(KeyboardInterrupt):
        install.setup_desktop(
            name="bus", url=None, secret=None, timeout_s=120, file_roots=None, apply=True
        )
    monkeypatch.setattr(install, "_write_desktop", real)
    r = setup("desktop")
    assert "completing the interrupted setup" in r.output
    assert desktop_entry()["env"]["BUS_CLIENT_TIMEOUT_S"] == "120"


def test_desktop_uninstall_leaves_other_servers_and_forgets_state(home, roots):
    desktop_cfg().parent.mkdir(parents=True)
    desktop_cfg().write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "k": 1}))
    setup("desktop", "--file-roots", str(roots))
    r = runner.invoke(cli.app, ["uninstall", "desktop", "--dry-run"])
    assert "[todo] Claude Desktop: remove MCP server `bus`" in r.output
    assert desktop_entry() is not None
    r = runner.invoke(cli.app, ["uninstall", "desktop", "--forget-secret"])
    assert r.exit_code == 0, r.output
    assert "[done] Claude Desktop: removed MCP server `bus`" in r.output
    assert json.loads(desktop_cfg().read_text()) == {
        "mcpServers": {"other": {"command": "x"}},
        "k": 1,
    }
    assert not (home / ".agentbus/clients/desktop.json").exists()
    r = runner.invoke(cli.app, ["uninstall", "desktop"])
    assert r.exit_code == 0 and "[done]" not in r.output


def test_doctor_reports_desktop(home, roots, monkeypatch):
    monkeypatch.setattr(cli, "_client_version", lambda command: None)
    monkeypatch.setattr(cli, "DESKTOP_PLIST", home / "missing.plist")
    url = "http://127.0.0.1:1"
    r = runner.invoke(cli.app, ["--url", url, "doctor"])
    assert "Claude Desktop" not in r.output  # optional: silent when not set up
    r = runner.invoke(cli.app, ["--url", url, "setup", "desktop", "--file-roots", str(roots)])
    assert r.exit_code == 0, r.output
    r = runner.invoke(cli.app, ["--url", url, "doctor"])
    assert "[ok  ] Claude Desktop [bus]: configured (waits up to 45s)" in r.output, r.output
    assert "[warn] Claude Desktop [bus]: Claude Desktop's tool timeout is unverified" in r.output
    assert f"Claude Desktop [bus]: file roots: {roots.resolve()}" in r.output
    assert "agentbus setup desktop" not in r.output  # nothing to repair


def test_doctor_reports_the_desktop_version_as_unverified(home, monkeypatch):
    import plistlib

    plist = home / "Info.plist"
    plist.write_bytes(plistlib.dumps({"CFBundleShortVersionString": "0.14.2"}))
    monkeypatch.setattr(cli, "_client_version", lambda command: None)
    monkeypatch.setattr(cli, "DESKTOP_PLIST", plist)
    r = runner.invoke(cli.app, ["--url", "http://127.0.0.1:1", "doctor"])
    assert "[warn] Claude Desktop 0.14.2: client behavior unverified" in r.output, r.output
    assert "agentbus setup desktop" not in r.output


def test_doctor_live_runs_the_desktop_shim(home, roots, tmp_path, monkeypatch):
    from tests.hubproc import running_hub

    monkeypatch.setattr(cli, "_client_version", lambda command: None)
    monkeypatch.setattr(cli, "DESKTOP_PLIST", home / "missing.plist")
    with running_hub(tmp_path / "hub") as hub:
        r = runner.invoke(
            cli.app, ["--url", hub.url, "setup", "desktop", "--file-roots", str(roots)]
        )
        assert r.exit_code == 0, r.output
        secret = desktop_entry()["env"]["BUS_SECRET"]
        r = runner.invoke(cli.app, ["--url", hub.url, "--token", "t", "doctor", "--live"])
        out = r.output
        assert "[ok  ] Claude Desktop live: handshake" in out, out
        assert "server/discover" not in out.split("Claude Desktop live: handshake")[0][-200:]
        assert "[ok  ] Claude Desktop live: join as doctor/doctor-" in out
        assert "(notifications: off)" in out
        assert "[ok  ] Claude Desktop live: message delivered" in out
        assert (
            "[ok  ] Claude Desktop live: waits up to 45s (Claude Desktop's tool timeout is "
            "unverified)" in out
        )
        assert "[ok  ] Claude Desktop live: session ended on SIGTERM" in out
        assert secret not in out
    r = runner.invoke(cli.app, ["--url", "http://127.0.0.1:1", "--token", "t", "doctor"])
    assert "Claude Desktop live" not in r.output


# Antigravity CLI


class FakeAgy:
    """`agy plugin install DIR | uninstall NAME | list --json | enable/disable NAME`, the way
    Antigravity CLI 1.5.27 does them: install copies DIR (permissions included) into its plugins
    directory, uninstall succeeds even when nothing is installed."""

    def __init__(self, home: Path) -> None:
        self.plugins = home / ".gemini/config/plugins"
        self.disabled: set[str] = set()
        self.calls: list[list[str]] = []
        self.fail_install = False

    def run(self, args: list[str]) -> tuple[bool, str, str]:
        import shutil

        self.calls.append(args)
        assert args[0] == "plugin", args
        if args[1] == "install":
            src = Path(args[2])
            if self.fail_install or not (src / "plugin.json").exists():
                return False, "", "Error: install failed"
            dest = self.plugins / src.name
            shutil.rmtree(dest, ignore_errors=True)
            shutil.copytree(src, dest)
            return True, f"  [ok]    {src.name}\n  Installed to {dest}", ""
        if args[1] == "uninstall":
            shutil.rmtree(self.plugins / args[2], ignore_errors=True)
            self.disabled.discard(args[2])
            return True, f'Uninstalled plugin "{args[2]}"', ""
        if args[1] in ("enable", "disable"):
            (self.disabled.discard if args[1] == "enable" else self.disabled.add)(args[2])
            return True, "", ""
        if args[1:] == ["list", "--json"]:
            found = [
                {"name": d.name, "enabled": d.name not in self.disabled,
                 "version": json.loads((d / "plugin.json").read_text()).get("version"),
                 "source": "antigravity", "path": str(d)}
                for d in sorted(self.plugins.iterdir())
            ] if self.plugins.exists() else []  # fmt: skip
            return True, json.dumps(found), ""
        raise AssertionError(args)

    def installed(self) -> Path:
        return self.plugins / "agentbus"

    def entry(self, name: str = "bus") -> dict | None:
        cfg = self.installed() / "mcp_config.json"
        return json.loads(cfg.read_text())["mcpServers"].get(name) if cfg.exists() else None


@pytest.fixture
def agy(home: Path, monkeypatch) -> FakeAgy:
    fake = FakeAgy(home)
    monkeypatch.setattr(install, "_agy", fake.run)
    real_which = install.shutil.which
    monkeypatch.setattr(
        install.shutil, "which", lambda n, *a, **k: "/bin/agy" if n == "agy" else real_which(n)
    )
    return fake


def secret_file(home: Path) -> Path:
    return home / ".agentbus/clients/antigravity/secret"


def test_antigravity_fresh_install_then_rerun_changes_nothing(home, agy):
    r = setup("antigravity")
    assert "[done] Antigravity CLI: installed the agentbus plugin" in r.output, r.output
    assert "Restart Antigravity CLI sessions" in r.output
    secret = saved(home, "antigravity")
    assert secret_file(home).read_text() == secret + "\n"
    assert secret_file(home).stat().st_mode & 0o777 == 0o600
    assert agy.entry() == {
        "command": SHIM,
        "args": [],
        "env": {
            "BUS_URL": "http://127.0.0.1:8765",
            "BUS_SECRET_FILE": str(secret_file(home)),
            "BUS_CLIENT_TIMEOUT_S": "600",
            "BUS_FILE_ROOTS_FROM": "pwd",
        },
        "timeoutSeconds": 600,
    }
    manifest = json.loads((agy.installed() / "plugin.json").read_text())
    assert manifest["name"] == "agentbus" and manifest["version"]
    # the secret is never in the plugin Antigravity copies into its own directory
    for f in agy.installed().iterdir():
        assert secret not in f.read_text()
    assert secret not in r.output
    calls = len(agy.calls)
    r = setup("antigravity")
    assert "[ok  ] Antigravity CLI: the agentbus plugin is up to date" in r.output, r.output
    assert [c for c in agy.calls[calls:] if c[1] != "list"] == []  # nothing reinstalled


def test_antigravity_dry_run_changes_nothing(home, agy):
    r = setup("antigravity", "--dry-run")
    assert "[todo] Antigravity CLI: install the agentbus plugin" in r.output, r.output
    assert "dry run: nothing changed" in r.output
    assert not (home / ".agentbus").exists() and not agy.installed().exists()


def test_antigravity_repairs_the_plugin_and_secret_file(home, agy):
    setup("antigravity", "--timeout", "300")
    secret = saved(home, "antigravity")
    # a stale shim path and an extra setting of the user's in the installed copy
    cfg = agy.installed() / "mcp_config.json"
    doc = json.loads(cfg.read_text())
    doc["mcpServers"]["bus"]["command"] = "/old/venv/bin/bus-shim"
    doc["mcpServers"]["bus"]["env"]["MINE"] = "1"
    cfg.write_text(json.dumps(doc))
    secret_file(home).unlink()
    r = setup("antigravity")
    assert "[done] Antigravity CLI: reinstalled the agentbus plugin" in r.output, r.output
    assert "command" in r.output and SECRET not in r.output
    e = agy.entry()
    assert e["command"] == SHIM and e["env"]["MINE"] == "1"
    assert e["timeoutSeconds"] == 300 and e["env"]["BUS_CLIENT_TIMEOUT_S"] == "300"  # kept
    assert secret_file(home).read_text() == secret + "\n"  # restored from the saved state
    secret_file(home).chmod(0o644)
    r = setup("antigravity")
    assert secret_file(home).stat().st_mode & 0o777 == 0o600
    assert saved(home, "antigravity") == secret


def test_antigravity_stray_secret_in_the_plugin_is_removed(home, agy):
    setup("antigravity")
    cfg = agy.installed() / "mcp_config.json"
    doc = json.loads(cfg.read_text())
    doc["mcpServers"]["bus"]["env"]["BUS_SECRET"] = SECRET
    cfg.write_text(json.dumps(doc))
    r = setup("antigravity")
    assert "reinstalled" in r.output and SECRET not in r.output
    assert "BUS_SECRET" not in agy.entry()["env"]


def test_antigravity_explicit_secret_and_file_roots(home, agy):
    work = home / "work"
    work.mkdir()
    setup("antigravity", "--secret", SECRET, "--file-roots", "~/work")
    assert secret_file(home).read_text() == SECRET + "\n"
    assert agy.entry()["env"]["BUS_FILE_ROOTS"] == str(work.resolve())
    setup("antigravity")
    assert agy.entry()["env"]["BUS_FILE_ROOTS"] == str(work.resolve())  # kept
    r = setup("antigravity", "--file-roots", str(home / "missing"), ok=False)
    assert r.exit_code == 1 and "not a directory" in r.output


def test_antigravity_needs_agy_and_refuses_push(home, monkeypatch):
    real_which = install.shutil.which
    monkeypatch.setattr(
        install.shutil, "which", lambda n, *a, **k: None if n == "agy" else real_which(n)
    )
    r = setup("antigravity", ok=False)
    assert r.exit_code == 1 and "`agy` is not on PATH" in r.output
    assert not (home / ".agentbus").exists()
    r = setup("antigravity", "--push", ok=False)
    assert r.exit_code != 0 and "can't wake" in r.output


def test_antigravity_failed_install_is_reported_and_completed_later(home, agy):
    agy.fail_install = True
    r = setup("antigravity", ok=False)
    assert r.exit_code == 1 and "`agy plugin install` failed" in r.output
    secret = saved(home, "antigravity")  # the plan was saved first
    agy.fail_install = False
    r = setup("antigravity")
    assert "completing the interrupted setup" in r.output, r.output
    assert saved(home, "antigravity") == secret and agy.entry() is not None


def test_antigravity_interrupted_secret_change_is_completed(home, agy, monkeypatch):
    setup("antigravity")
    old = saved(home, "antigravity")
    real_sync = install._sync_secret_file

    def crash(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(install, "_sync_secret_file", crash)
    runner.invoke(cli.app, ["setup", "antigravity", "--secret", SECRET])
    assert saved(home, "antigravity") == SECRET  # the plan was saved first
    assert secret_file(home).read_text() == old + "\n"
    monkeypatch.setattr(install, "_sync_secret_file", real_sync)
    r = setup("antigravity")
    assert "completing the interrupted setup" in r.output, r.output
    assert saved(home, "antigravity") == SECRET
    assert secret_file(home).read_text() == SECRET + "\n"


def test_antigravity_unreadable_secret_file_is_replaced(home, agy):
    setup("antigravity")
    secret = saved(home, "antigravity")
    secret_file(home).chmod(0)
    r = setup("antigravity", "--dry-run")
    assert "[todo] Antigravity CLI: write the secret file" in r.output, r.output
    r = setup("antigravity")
    assert "[done] Antigravity CLI: wrote the secret file" in r.output, r.output
    assert secret_file(home).stat().st_mode & 0o777 == 0o600
    assert secret_file(home).read_text() == secret + "\n"


def test_antigravity_disabled_plugin_is_reported(home, agy):
    setup("antigravity")
    agy.disabled.add("agentbus")
    r = setup("antigravity", ok=False)
    assert "agy plugin enable agentbus" in r.output and r.exit_code == 1


def test_antigravity_uninstall_and_forget(home, agy):
    setup("antigravity")
    r = runner.invoke(cli.app, ["uninstall", "antigravity", "--dry-run"])
    assert "[todo] Antigravity CLI: remove the agentbus plugin" in r.output
    assert agy.installed().exists()
    r = runner.invoke(cli.app, ["uninstall", "antigravity"])
    assert r.exit_code == 0 and "[done] Antigravity CLI: removed the agentbus plugin" in r.output
    assert not agy.installed().exists() and secret_file(home).exists()
    secret = saved(home, "antigravity")
    setup("antigravity")  # a reinstall resumes the same secret
    assert secret_file(home).read_text() == secret + "\n"
    r = runner.invoke(cli.app, ["uninstall", "antigravity", "--forget-secret"])
    assert r.exit_code == 0, r.output
    assert not (home / ".agentbus/clients/antigravity.json").exists()
    assert not secret_file(home).exists()
    r = runner.invoke(cli.app, ["uninstall", "antigravity"])
    assert r.exit_code == 0 and "[done]" not in r.output


def test_antigravity_uninstall_only_removes_the_named_server(home, agy):
    setup("antigravity")
    r = runner.invoke(cli.app, ["uninstall", "antigravity", "--name", "other"])
    assert r.exit_code == 0, r.output
    assert "no MCP server `other` in the agentbus plugin" in r.output
    assert agy.installed().exists()
    # a broken plugin is still removed: it can't be checked, and it's agentbus's own
    (agy.installed() / "mcp_config.json").write_text("{")
    r = runner.invoke(cli.app, ["uninstall", "antigravity", "--name", "other"])
    assert "[done] Antigravity CLI: removed the agentbus plugin" in r.output, r.output
    assert not agy.installed().exists()


def test_doctor_reports_antigravity(home, agy, monkeypatch):
    monkeypatch.setattr(cli, "_client_version", lambda command: None)
    monkeypatch.setattr(cli, "DESKTOP_PLIST", home / "missing.plist")
    url = "http://127.0.0.1:1"
    r = runner.invoke(cli.app, ["--url", url, "doctor"])
    assert "Antigravity CLI" not in r.output  # optional: silent when not set up
    r = runner.invoke(cli.app, ["--url", url, "setup", "antigravity"])
    assert r.exit_code == 0, r.output
    r = runner.invoke(cli.app, ["--url", url, "doctor"])
    out = r.output
    assert "[ok  ] Antigravity CLI [bus]: configured (waits up to 585s)" in out, out
    assert (
        "Antigravity CLI [bus]: file roots: the directory the client is started in (its $PWD" in out
    )
    assert "agentbus setup antigravity" not in out  # nothing to repair
    secret_file(home).chmod(0o644)
    agy.disabled.add("agentbus")
    out = runner.invoke(cli.app, ["--url", url, "doctor"]).output
    assert "[FAIL] Antigravity CLI [bus]: BUS_SECRET_FILE" in out and "chmod 600" in out
    assert "[FAIL] Antigravity CLI: the agentbus plugin is disabled" in out
    assert "`agentbus setup antigravity`" in out
    cfg = agy.installed() / "mcp_config.json"
    doc = json.loads(cfg.read_text())
    doc["mcpServers"]["bus"]["timeoutSeconds"] = 120
    cfg.write_text(json.dumps(doc))
    out = runner.invoke(cli.app, ["--url", url, "doctor"]).output
    assert "exceeds the client's tool timeout 120s" in out
    del doc["mcpServers"]["bus"]["timeoutSeconds"]  # Antigravity's default: 180 s
    cfg.write_text(json.dumps(doc))
    out = runner.invoke(cli.app, ["--url", url, "doctor"]).output
    assert "exceeds the client's tool timeout 180s" in out
    doc["mcpServers"]["bus"]["timeoutSeconds"] = 0  # Antigravity: 0 keeps the default
    cfg.write_text(json.dumps(doc))
    out = runner.invoke(cli.app, ["--url", url, "doctor"]).output
    assert "exceeds the client's tool timeout 180s" in out, out
    doc["mcpServers"]["bus"]["timeoutSeconds"] = -1  # Antigravity: no limit
    cfg.write_text(json.dumps(doc))
    out = runner.invoke(cli.app, ["--url", url, "doctor"]).output
    assert "exceeds the client's tool timeout" not in out and "timeoutSeconds" not in out, out
    doc["mcpServers"]["bus"]["timeoutSeconds"] = "soon"
    cfg.write_text(json.dumps(doc))
    out = runner.invoke(cli.app, ["--url", url, "doctor"]).output
    assert "[FAIL] Antigravity CLI [bus]: timeoutSeconds='soon' is not a number" in out, out
    doc["mcpServers"]["bus"]["timeoutSeconds"] = 600
    doc["mcpServers"]["bus"]["env"]["BUS_FILE_ROOTS_FROM"] = "home"
    cfg.write_text(json.dumps(doc))
    out = runner.invoke(cli.app, ["--url", url, "doctor"]).output
    assert "[FAIL] Antigravity CLI [bus]: BUS_FILE_ROOTS_FROM='home' is not cwd or pwd" in out
    doc["mcpServers"]["bus"]["env"]["BUS_FILE_ROOTS_FROM"] = ""  # the shim's default, cwd
    cfg.write_text(json.dumps(doc))
    out = runner.invoke(cli.app, ["--url", url, "doctor"]).output
    assert "BUS_FILE_ROOTS_FROM" not in out, out
    import shutil

    shutil.rmtree(agy.installed())
    out = runner.invoke(cli.app, ["--url", url, "doctor"]).output
    assert "[warn] Antigravity CLI: the agentbus plugin isn't installed" in out


def test_doctor_live_runs_the_antigravity_shim(home, agy, tmp_path, monkeypatch):
    from tests.hubproc import running_hub

    monkeypatch.setattr(cli, "_client_version", lambda command: None)
    monkeypatch.setattr(cli, "DESKTOP_PLIST", home / "missing.plist")
    with running_hub(tmp_path / "hub") as hub:
        r = runner.invoke(cli.app, ["--url", hub.url, "setup", "antigravity"])
        assert r.exit_code == 0, r.output
        secret = saved(home, "antigravity")
        r = runner.invoke(cli.app, ["--url", hub.url, "--token", "t", "doctor", "--live"])
        out = r.output
        assert "[ok  ] Antigravity CLI live: handshake" in out, out
        assert "[ok  ] Antigravity CLI live: join as doctor/doctor-" in out
        assert "[ok  ] Antigravity CLI live: message delivered" in out
        assert "[ok  ] Antigravity CLI live: waits up to 540s" in out
        assert "[ok  ] Antigravity CLI live: delivery acked" in out
        # Antigravity stops its MCP servers by closing stdin, not with a signal
        assert "[ok  ] Antigravity CLI live: session ended on stdin close" in out
        assert secret not in out


@pytest.mark.parametrize("bad", ["", "bus; id", "bus name", "../bus", "bus$x", "a/b"])
def test_setup_and_uninstall_reject_invalid_server_name(home, claude, roots, agy, bad):
    for cmd in (
        ["setup", "claude", "--name", bad],
        ["setup", "codex", "--name", bad],
        ["setup", "desktop", "--file-roots", str(roots), "--name", bad],
        ["setup", "antigravity", "--name", bad],
        ["uninstall", "claude", "--name", bad],
        ["uninstall", "codex", "--name", bad],
        ["uninstall", "desktop", "--name", bad],
        ["uninstall", "antigravity", "--name", bad],
    ):
        r = runner.invoke(cli.app, cmd)
        assert r.exit_code == 1, f"{cmd}: {r.output}"
        assert "[FAIL]" in r.output and "--name" in r.output, r.output
    assert claude.calls == []
    assert not (home / ".local/bin/claude-bus").exists()


def test_setup_accepts_valid_custom_server_name(home, claude):
    r = setup("claude", "--name", "agent-bus_2")
    assert r.exit_code == 0, r.output
    assert claude.entry("agent-bus_2") is not None
    script = (home / ".local/bin/claude-bus").read_text()
    assert "server:agent-bus_2" in script and "mcp__agent-bus_2__confirm_delivery" in script
