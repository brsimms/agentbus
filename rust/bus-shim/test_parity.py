"""Compare the opt-in Rust process with the Python shim against the local test hub."""

import json
from pathlib import Path

import pytest

from tests.hubproc import running_hub
from tests.shim import test_shim_process as process
from tests.shim.test_fixtures_replay import load, replay
from tests.shim.test_fixtures_replay import test_recorded_handshake_still_works as replay_case

BINARY = Path(__file__).parent / "target" / "release" / "bus-shim-rust"


@pytest.fixture
def rust_shim(monkeypatch):
    assert BINARY.is_file(), "cargo build --release --manifest-path rust/bus-shim/Cargo.toml"
    monkeypatch.setattr(process, "SHIM", BINARY)
    return BINARY


@pytest.mark.parametrize("name", ["claude-plain", "claude-push", "codex"])
def test_recorded_handshakes(rust_shim, tmp_path, name):
    replay_case(tmp_path, name)


def test_tool_inventory_matches_python(rust_shim, monkeypatch):
    frames = load("codex")["frames"][:3]

    def record():
        shim = process.RawShim(process.shim_env("http://127.0.0.1:1"))
        try:
            return replay(shim, frames)
        finally:
            shim.proc.stdin.close()
            assert shim.finish()[0] == 0

    rust = record()
    monkeypatch.undo()
    python = record()
    assert rust[0] == python[0]
    assert rust[1]["result"]["tools"] == python[1]["result"]["tools"]


@pytest.mark.parametrize("how", ["SIGTERM", "SIGINT", "SIGHUP", "stdin EOF"])
def test_shutdown(rust_shim, tmp_path, how):
    process.test_shutdown_ends_hub_session(tmp_path, how)


@pytest.mark.asyncio
async def test_delivery(rust_shim, tmp_path):
    await process.test_end_to_end_with_mcp_client(tmp_path)


def test_wait_cancels_and_preserves_inbox(rust_shim, tmp_path):
    with running_hub(tmp_path) as hub:
        reader = process.RawShim(process.shim_env(hub.url))
        peer = process.RawShim(process.shim_env(hub.url, secret="alternate-test-secret-" * 2))
        try:
            for shim, name in ((reader, "reviewer"), (peer, "developer")):
                shim.initialize()
                shim.call("join", name=name)
            reader.send(
                {
                    "jsonrpc": "2.0",
                    "id": "cancel-me",
                    "method": "tools/call",
                    "params": {"name": "read", "arguments": {"wait": True}},
                }
            )

            def listening():
                agents = peer.call("list_agents")["items"]
                return next(a["listening"] for a in agents if a["name"] == "reviewer")

            process.wait_for(listening)
            reader.send(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": "cancel-me"},
                }
            )
            process.wait_for(lambda: not listening())
            sent = peer.call("send", to="reviewer", body="still unread")
            result = reader.call("read")
            assert [m["id"] for m in result["messages"]] == [sent["message_id"]]
            assert all("seq" not in m for m in result["messages"])
            assert not any(
                json.loads(line).get("id") == "cancel-me" for line in reader.stdout_lines
            )
        finally:
            for shim in (reader, peer):
                shim.proc.stdin.close()
                assert shim.finish()[0] == 0


@pytest.mark.parametrize(
    "case",
    [
        "test_claude_push",
        "test_codex_push",
        "test_push_off_changes_nothing",
        "test_claude_push_notices_messages_waiting_at_join",
    ],
)
def test_push_receipts(rust_shim, tmp_path, case):
    from tests.shim import test_push_process

    getattr(test_push_process, case)(tmp_path)


@pytest.mark.parametrize("use_rust", [False, True], ids=["python", "rust"])
def test_tools_against_hub(monkeypatch, tmp_path, use_rust):
    if use_rust:
        assert BINARY.is_file()
        monkeypatch.setattr(process, "SHIM", BINARY)
    root = tmp_path / "allowed"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "escape").symlink_to(outside)
    (outside / "private.txt").write_text("secret")
    (root / "report.json").write_text('{"ok": true}')
    (root / "tricky.txt").write_bytes(b"x\xe2\x82q")
    with running_hub(tmp_path) as hub:
        shims = [
            process.RawShim(
                process.shim_env(
                    hub.url,
                    secret=f"{name}-prototype-test-secret" * 2,
                    BUS_FILE_ROOTS=str(root),
                    BUS_CLIENT_TIMEOUT_S="20",
                )
            )
            for name in ("dev", "rev")
        ]
        dev, rev = shims
        try:
            for shim, name in zip(shims, ("dev", "rev"), strict=True):
                shim.initialize()
                joined = shim.call("join", name=name)
                assert joined["name"] == name and "session_token" not in joined
            assert dev.call("whoami")["name"] == "dev"
            assert {a["name"] for a in dev.call("list_agents")["items"]} == {"dev", "rev"}
            assert "already_joined" in tool_error(dev, "join", name="other")
            blob = dev.call("put_blob", path=str(root / "report.json"))
            sent = dev.call(
                "send", to="rev", title="Review", body="review café", refs=[blob["blob_id"]]
            )
            assert "seq" not in sent
            thread = sent["thread"]
            assert rev.call("list_threads", mine_only=True)["items"][0]["unread_count"] == 1
            read = rev.call("read", wait=True, timeout_s=300)
            assert read["wait_s"] == 5
            assert read["clamped_by"] == "client tool timeout (BUS_CLIENT_TIMEOUT_S=20)"
            msg = read["messages"][0]
            assert msg["body"] == "review café" and "seq" not in msg
            assert msg["refs"] == [blob["blob_id"]]
            history = rev.call("history", thread=thread)
            assert history["messages"][0]["id"] == sent["message_id"]
            assert (
                rev.call("history", after=sent["message_id"])["next_cursor"] == sent["message_id"]
            )
            assert rev.call("search", q="café")["results"][0]["message"]["id"] == sent["message_id"]
            assert rev.call("update_thread", thread=thread, title="Reviewed")["title"] == "Reviewed"
            assert rev.call("leave_thread", thread=thread)["ok"]
            assert rev.call("join_thread", thread=thread)["ok"]
            assert rev.call("get_blob", blob_id=blob["blob_id"])["mime"] == "application/json"
            dest = root / "copy.json"
            assert rev.call("get_blob", blob_id=blob["blob_id"], save_to=str(dest))[
                "saved_to"
            ] == str(dest.resolve())
            assert dest.read_text() == '{"ok": true}'
            assert "file_exists" in tool_error(
                rev, "get_blob", blob_id=blob["blob_id"], save_to=str(dest)
            )
            assert "path_outside_roots" in tool_error(
                dev, "put_blob", path=str(root / "escape" / "private.txt")
            )
            assert "path_outside_roots" in tool_error(
                rev, "get_blob", blob_id=blob["blob_id"], save_to=str(root / "escape" / "drop.txt")
            )
            assert not (outside / "drop.txt").exists()
            tricky = dev.call("put_blob", path=str(root / "tricky.txt"), mime="text/plain")
            part = dev.call("get_blob", blob_id=tricky["blob_id"], max_chars=2)
            assert part["content"] == "x�" and part["next_offset"] == 2
            unicode = dev.call("put_blob", content="✓abc")
            part = dev.call("get_blob", blob_id=unicode["blob_id"], offset=1)
            assert part["content"] == "abc" and part["next_offset"] == 6
        finally:
            for shim in shims:
                shim.proc.stdin.close()
                assert shim.finish()[0] == 0


def tool_error(shim, tool, **args):
    result = shim.request("tools/call", {"name": tool, "arguments": args})["result"]
    assert result["isError"], result
    return result["content"][0]["text"]


def test_rejects_missing_secret_and_exits_on_early_eof(rust_shim, tmp_path):
    import subprocess

    process.test_refuses_to_start_without_secret(tmp_path)
    env = process.shim_env("http://127.0.0.1:1")
    result = subprocess.run([rust_shim], env=env, check=False, capture_output=True, input=b"")
    assert result.returncode == 0 and result.stdout == b""


def test_recovers_when_hub_restarts(rust_shim, tmp_path):
    process.test_hub_restart_under_a_waiting_shim(tmp_path)
