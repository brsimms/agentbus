"""The `agentbus` CLI against an in-process hub, plus setup and doctor."""

import contextlib
import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from agentbus.cli import main as cli
from agentbus.hub import archive
from tests.helpers import ADMIN_TOKEN, SECRET_B, ack, join, read, send

SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"
runner = CliRunner()


@pytest.fixture
def hub_cli(app, monkeypatch):
    """Run CLI commands against the test app; returns invoke(*args) -> Result."""
    tc = TestClient(app, base_url="http://hub")
    monkeypatch.setattr(cli, "make_http", lambda url: contextlib.nullcontext(tc))
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.delenv("BUS_URL", raising=False)

    def invoke(*args: str, ok: bool = True):
        result = runner.invoke(cli.app, list(args))
        if ok:
            assert result.exit_code == 0, result.output
        return result

    return invoke


@pytest.fixture
async def convo(client):
    dev = await join(client, "developer")
    rev = await join(client, "reviewer1", secret=SECRET_B)
    t = (await send(client, dev, "the parser drops commas", to="reviewer1", kind="request"))[
        "thread"
    ]
    await send(client, rev, "fixed in parse()", thread=t)
    return {"dev": dev, "rev": rev, "thread": t}


def test_groups(hub_cli):
    assert "default" in hub_cli("groups", "list").output
    out = hub_cli("groups", "create", "proj", "--locked").output
    assert "proj" in out and "locked" in out
    assert "open" in hub_cli("groups", "unlock", "proj").output
    assert "locked" in hub_cli("groups", "lock", "proj").output
    data = json.loads(hub_cli("--json", "groups", "list").output)
    assert {g["name"] for g in data} == {"default", "proj"}


async def test_agents_list_and_manage(hub_cli, client, convo):
    await join(client, "x", group="other", secret=SECRET_C)
    out = hub_cli("agents", "list").output
    assert "GROUP" in out and "developer" in out and "other" in out
    assert "PUSH" in out and "LISTENING" in out and "LAST CALL" in out
    out = hub_cli("agents", "list", "--group", "other").output
    assert "x" in out and "developer" not in out
    hub_cli("agents", "read-only", "default", "reviewer1", "--on")
    agents = json.loads(hub_cli("--json", "agents", "list", "--group", "default").output)
    assert {a["name"]: a["read_only"] for a in agents}["reviewer1"] is True
    hub_cli("agents", "read-only", "default", "reviewer1", "--off")
    assert hub_cli("agents", "release", "other", "x").output.strip() == "released other/x"
    released = json.loads(hub_cli("--json", "agents", "list", "--group", "other").output)
    assert released[0]["released"] is True
    assert "retired other/x" in hub_cli("agents", "retire", "other", "x").output


async def test_threads_history_search(hub_cli, convo):
    out = hub_cli("threads", "list", "--group", "default").output
    assert convo["thread"] in out and "developer, reviewer1" in out
    out = hub_cli("history", convo["thread"]).output
    assert "developer → reviewer1 (request)" in out and "    fixed in parse()" in out
    out = hub_cli("search", "parser", "--group", "default").output
    assert "the [parser] drops commas" in out
    assert "(no matches)" in hub_cli("search", "zebra", "--group", "default").output


async def test_export(hub_cli, convo, tmp_path: Path):
    md = hub_cli("export", convo["thread"]).output
    assert md.startswith("# Untitled thread") and "**developer → reviewer1** · request" in md
    dest = tmp_path / "t.json"
    hub_cli("export", convo["thread"], "--format", "json", "--events", "-o", str(dest))
    data = json.loads(dest.read_text())
    assert len(data["messages"]) == 2 and data["events"]


async def test_events(hub_cli, convo):
    out = hub_cli("events", "--type", "send").output
    assert out.count(" send ") == 2 and "default" in out
    out = hub_cli("events", "--thread", convo["thread"], "--agent", "reviewer1").output
    assert "reviewer1" in out and "developer " not in out


async def test_post_as_human_and_inbox(hub_cli, client, convo):
    out = hub_cli("post", "--group", "default", "--thread", convo["thread"], "go with B").output
    assert "MESSAGE" in out and convo["thread"] in out
    got = await read(client, convo["dev"])
    assert [(m["from"], m["body"]) for m in got["messages"]][-1] == ("human", "go with B")
    await ack(client, convo["dev"], got["delivery_id"])
    out = hub_cli("agents", "inbox", "default", "reviewer1").output
    assert out.startswith("2 pending for default/reviewer1")
    assert "(request, unread)" in out and "go with B" in out


def test_errors(hub_cli, monkeypatch):
    r = hub_cli("history", "t_nope", ok=False)
    assert r.exit_code == 1 and "404 thread_not_found" in r.output
    monkeypatch.delenv("ADMIN_TOKEN")
    r = hub_cli("groups", "list", ok=False)
    assert r.exit_code == 1 and "ADMIN_TOKEN is not set" in r.output


def test_hub_unreachable(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "x")
    r = runner.invoke(cli.app, ["--url", "http://127.0.0.1:1", "groups", "list"])
    assert r.exit_code == 1 and "cannot reach the hub" in r.output


def test_secret_new():
    a = runner.invoke(cli.app, ["secret", "new"]).output.strip()
    b = runner.invoke(cli.app, ["secret", "new"]).output.strip()
    assert len(a) >= 32 and a != b


# setup


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.delenv("BUS_URL", raising=False)
    return tmp_path


# doctor


def _codex(home: Path, tool_timeout: int, client_timeout: str, secret: str = SECRET_C) -> None:
    p = home / ".codex" / "config.toml"
    p.parent.mkdir(exist_ok=True)
    p.write_text(
        "[mcp_servers.bus]\n"
        'command = "/x/.venv/bin/bus-shim"\n'
        f'env = {{ BUS_URL = "http://127.0.0.1:8765", BUS_SECRET = "{secret}", '
        f'BUS_CLIENT_TIMEOUT_S = "{client_timeout}" }}\n'
        f"tool_timeout_sec = {tool_timeout}\n"
    )


def _claude(home: Path, env: dict) -> None:
    cfg = {"mcpServers": {"bus": {"command": "/x/.venv/bin/bus-shim", "env": env}}}
    (home / ".claude.json").write_text(json.dumps(cfg))


@pytest.fixture
def doctor(app, home, monkeypatch):
    tc = TestClient(app, base_url="http://hub")
    monkeypatch.setattr(cli, "make_http", lambda url: contextlib.nullcontext(tc))
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN_TOKEN)
    return lambda: runner.invoke(cli.app, ["doctor"])


def test_doctor_all_good(doctor, home):
    _codex(home, 600, "600")
    _claude(
        home,
        {"BUS_URL": "http://127.0.0.1:8765", "BUS_SECRET": SECRET_C, "BUS_CLIENT_TIMEOUT_S": "600"},
    )
    r = doctor()
    assert r.exit_code == 0, r.output
    assert "[ok  ] hub reachable" in r.output and "[ok  ] admin token accepted" in r.output
    assert "[ok  ] Codex [bus]: configured (waits up to 585s)" in r.output
    assert "[ok  ] Codex [bus]: file roots: the directory the client is started in" in r.output
    assert "[ok  ] Claude Code [bus]: configured" in r.output


def test_doctor_flags_short_waits(doctor, home):
    """Default client timeout -> 45 s waits."""
    _codex(home, 60, "60")
    r = doctor()
    assert r.exit_code == 0
    assert "[warn] Codex [bus]: BUS_CLIENT_TIMEOUT_S=60 caps each wait at 45s" in r.output
    assert "[warn] Claude Code: no bus-shim MCP server configured" in r.output
    assert "re-run `agentbus setup claude` / `agentbus setup codex`" in r.output


def test_doctor_fails_on_dangerous_mismatch(doctor, home):
    _codex(home, 60, "600")  # shim waits longer than Codex will: messages can be lost
    r = doctor()
    assert r.exit_code == 1
    assert "[FAIL] Codex [bus]: BUS_CLIENT_TIMEOUT_S=600 exceeds the client's tool timeout 60s" in (
        r.output
    )


def test_doctor_bad_secret_and_url(doctor, home):
    _claude(home, {"BUS_URL": "http://elsewhere:1", "BUS_SECRET": "short"})
    r = doctor()
    assert r.exit_code == 1
    assert "BUS_URL is 'http://elsewhere:1'" in r.output and "BUS_SECRET missing" in r.output


def test_doctor_hub_down(home, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "x")
    r = runner.invoke(cli.app, ["--url", "http://127.0.0.1:1", "doctor"])
    assert r.exit_code == 1 and "[FAIL] hub not reachable" in r.output


# safe TOML, timeout validation


def test_doctor_reports_notifications(doctor, home):
    env = {"BUS_URL": "http://127.0.0.1:8765", "BUS_SECRET": SECRET_C,
           "BUS_CLIENT_TIMEOUT_S": "600", "BUS_PUSH": "claude"}  # fmt: skip
    _claude(home, env)
    r = doctor()
    assert "[warn] Claude Code [bus]: BUS_PUSH=claude in the MCP config" in r.output
    _codex(home, 600, "600")
    cfg = home / ".codex/config.toml"
    cfg.write_text(cfg.read_text().replace('"600" }', '"600", BUS_PUSH = "codex" }'))
    r = doctor()
    assert "[ok  ] Codex [bus]: configured (waits up to 585s; notifications: codex)" in r.output
    _claude(home, env | {"BUS_PUSH": "pager"})
    r = doctor()
    assert r.exit_code == 1 and "BUS_PUSH='pager' is not off/claude/codex" in r.output


async def test_post_with_title_and_queue(hub_cli, client, convo):
    await client.post("/v1/sessions/end", headers={"Authorization": f"Bearer {convo['dev']}"})
    r = hub_cli("post", "--group", "default", "--to", "developer", "hi", ok=False)
    assert r.exit_code == 1 and "recipient_inactive" in r.output
    hub_cli("post", "--group", "default", "--to", "developer", "--title", "Push check",
            "--queue", "for later")  # fmt: skip
    threads = hub_cli("--json", "threads", "list", "--group", "default").output
    assert '"title": "Push check"' in threads


def test_doctor_reports_file_roots(doctor, home):
    env = {"BUS_URL": "http://127.0.0.1:8765", "BUS_SECRET": SECRET_C,
           "BUS_CLIENT_TIMEOUT_S": "600", "BUS_FILE_ROOTS": "/work/a:/work/b"}  # fmt: skip
    _claude(home, env)
    r = doctor()
    assert "[ok  ] Claude Code [bus]: file roots: /work/a:/work/b" in r.output
    _claude(home, env | {"BUS_FILE_ROOTS": ""})
    r = doctor()
    assert r.exit_code == 1 and "BUS_FILE_ROOTS is empty" in r.output
    # reported (and failed) even when another warning returns early
    _claude(home, env | {"BUS_FILE_ROOTS": "", "BUS_PUSH": "claude"})
    r = doctor()
    assert r.exit_code == 1 and "BUS_FILE_ROOTS is empty" in r.output


async def test_stats_and_archive_commands(hub_cli, client, convo, clock, monkeypatch):
    out = hub_cli("stats").output
    assert "TABLE" in out and "messages" in out and "deliveries:" in out
    assert "open database connections" in out
    # A hub from before db_connections existed still renders.
    real = archive.stats
    monkeypatch.setattr(archive, "stats", lambda *a: {
        k: v for k, v in real(*a).items() if k != "db_connections"})  # fmt: skip
    out = hub_cli("stats").output
    assert "deliveries:" in out and "open database connections" not in out
    monkeypatch.setattr(archive, "stats", real)
    clock.advance(3 * 86400)
    out = hub_cli("archive", "--older-than", "1", "--dry-run").output
    assert "would move" in out and "events" in out
    out = hub_cli("archive", "--older-than", "1").output
    assert "moved" in out and "archive: " in out
    assert "archive 2026" in hub_cli("stats").output


# scoped archive, deletes, archives list


async def test_scoped_archive_and_thread_delete_commands(hub_cli, client, convo, monkeypatch):
    t = convo["thread"]
    out = hub_cli("archive", "--thread", t, "--dry-run").output
    assert "1 named thread(s): would move nothing" in out and "open, so skipped" in out
    r = hub_cli("threads", "delete", t, "--include-open", ok=False)
    assert r.exit_code == 1 and "pass --yes" in r.output  # no terminal: must be explicit
    out = hub_cli("threads", "delete", t, "--include-open", "--dry-run").output
    assert "would delete" in out and "1 threads" in out and t in out
    # in a terminal: preview, then ask; "no" changes nothing
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    r = runner.invoke(cli.app, ["threads", "delete", t, "--include-open"], input="n\n")
    assert r.exit_code == 0 and "would delete" in r.output and "nothing changed" in r.output
    r = runner.invoke(cli.app, ["threads", "delete", t, "--include-open"], input="y\n")
    assert r.exit_code == 0, r.output
    assert "deleted" in r.output and "nothing was written to disk" in r.output
    monkeypatch.setattr(cli, "_interactive", lambda: False)
    r = hub_cli("archive", "--group", "nope", "--older-than", "1", ok=False)
    assert r.exit_code == 1 and "group_not_found" in r.output


async def test_groups_delete_and_lists(hub_cli, client, convo):
    out = hub_cli("groups", "list").output
    assert "AGENTS ACT/ALL" in out and "2/2" in out and "1/0" in out
    r = hub_cli("groups", "delete", "default", "--yes", ok=False)
    assert r.exit_code == 1 and "group_in_use" in r.output
    out = hub_cli("groups", "delete", "default", "--dry-run").output
    assert "group default (all of it): would move" in out and "in use: active agents" in out
    out = hub_cli("groups", "delete", "default", "--force", "--yes").output
    assert "moved" in out and "archive: " in out
    assert "default" not in hub_cli("groups", "list").output
    out = hub_cli("archives", "list").output
    assert "delete_group" in out and "group default" in out


async def test_orphan_blob_commands(hub_cli, client, convo, clock):
    from tests.helpers import put_blob

    await put_blob(client, convo["dev"], b"loose")
    clock.advance(3601)
    out = hub_cli("blobs", "orphans").output
    assert "default" in out and "total: 1 blob(s)" in out
    r = hub_cli("blobs", "delete-orphans", ok=False)
    assert r.exit_code == 1 and "pass --yes" in r.output
    out = hub_cli("blobs", "delete-orphans", "--yes").output
    assert "orphan blobs (older than 3600s): deleted 1 blobs" in out
    assert "total: 0 blob(s)" in hub_cli("blobs", "orphans").output


async def test_orphan_commands_show_stray_files_and_partial_failures(
    hub_cli, client, convo, hub, monkeypatch
):
    """Stray files are listed, and files that couldn't be removed are a warning
    (and a failure exit), never a silent success."""
    import os
    import time

    from agentbus.hub import archive as archive_mod

    d = hub.config.blob_dir / "g_gone"
    d.mkdir(parents=True)
    (d / "b_stray").write_bytes(b"stray")
    old = time.time() - 7200
    os.utime(d / "b_stray", (old, old))
    out = hub_cli("blobs", "orphans").output
    assert "stray files (in the blob store, no blob): 1" in out and "g_gone/b_stray" in out

    def refuse(root, rel):
        raise PermissionError("no")

    monkeypatch.setattr(archive_mod, "_unlink_in_store", refuse)
    r = hub_cli("blobs", "delete-orphans", "--yes", ok=False)
    assert r.exit_code == 1 and "warning: 1 file(s) couldn't be removed" in r.output
    assert "g_gone/b_stray" in r.output and (d / "b_stray").exists()


async def test_cli_encodes_path_segments(hub_cli, client, convo):
    """Path metacharacters in CLI arguments stay inside the target route, never traversing."""
    # Without encoding, `../groups#` would traverse out of the target route.
    r = hub_cli("groups", "lock", "../groups#", ok=False)
    assert r.exit_code == 1 and "not_found" in r.output
    r = hub_cli("agents", "release", "default", "../../groups#", ok=False)
    assert r.exit_code == 1 and "not_found" in r.output
    r = hub_cli("sessions", "revoke", "../groups#", ok=False)
    assert r.exit_code == 1 and "not_found" in r.output
    r = hub_cli("export", "../../groups#", ok=False)
    assert r.exit_code == 1 and "not_found" in r.output
    # Empty and dot-segments fail cleanly instead of normalizing into parent routes.
    for bad in ("", ".", ".."):
        r = hub_cli("groups", "lock", bad, ok=False)
        assert r.exit_code == 1 and "invalid" in r.output
        r = hub_cli("agents", "release", "default", bad, ok=False)
        assert r.exit_code == 1 and "invalid" in r.output
        r = hub_cli("sessions", "revoke", bad, ok=False)
        assert r.exit_code == 1 and "invalid" in r.output
        r = hub_cli("export", bad, ok=False)
        assert r.exit_code == 1 and "invalid" in r.output
    # Normal names and IDs still round-trip cleanly after encoding.
    assert "locked" in hub_cli("groups", "lock", "default").output
    assert "open" in hub_cli("groups", "unlock", "default").output
    assert convo["thread"] in hub_cli("export", convo["thread"]).output
