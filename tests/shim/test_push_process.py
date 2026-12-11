"""Push wake-ups end to end: a real hub, the real `bus-shim` with push on,
and a peer sending messages over HTTP. Codex is replaced by a script that records its args."""

import json
import shlex
import stat
import time
from contextlib import closing
from pathlib import Path

import httpx

from agentbus.proof import compute_proof
from tests.hubproc import running_hub
from tests.shim.harness import SECRETS
from tests.shim.test_shim_process import RawShim, db, shim_env, wait_for

PEER_SECRET = SECRETS["container"]


def peer(url: str, name: str = "lead") -> httpx.Client:
    http = httpx.Client(base_url=url)
    proof = compute_proof(PEER_SECRET, "default", name)
    token = http.post("/v1/join", json={"name": name, "proof": proof}).json()["session_token"]
    http.headers["Authorization"] = f"Bearer {token}"
    return http


def notices(shim: RawShim) -> list[dict]:
    frames = [json.loads(line) for line in shim.stdout_lines]
    return [f for f in frames if f.get("method") == "notifications/claude/channel"]


def test_claude_push(tmp_path: Path):
    with running_hub(tmp_path) as hub:
        shim = RawShim(
            shim_env(hub.url, BUS_PUSH="claude", BUS_PUSH_INTERVAL_S="2", BUS_PUSH_QUIET_S="1")
        )
        # protocol 2026-07-28 probe: refused, so Claude Code uses the classic handshake
        probe = shim.request("server/discover", {})
        assert probe["error"]["code"] == -32601
        init = shim.request(
            "initialize",
            {"protocolVersion": "2025-11-25", "capabilities": {},
             "clientInfo": {"name": "claude-code", "version": "0"}},
        )  # fmt: skip
        assert init["result"]["capabilities"]["experimental"] == {"claude/channel": {}}
        instructions = init["result"]["instructions"]
        assert "After joining, check your inbox once" in instructions
        assert "keep reading while `has_more` is true" in instructions
        shim.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        resp = shim.request("tools/call", {"name": "join", "arguments": {"name": "developer"}})
        assert "notifications: on (claude)" in resp["result"]["content"][0]["text"]

        lead = peer(hub.url)
        agents = {a["name"]: a for a in lead.get("/v1/agents").json()}
        assert agents["developer"]["push"] == "claude"

        lead.post("/v1/messages", json={"body": "secret plan", "to": "developer"})
        wait_for(lambda: notices(shim), timeout=8)
        first = notices(shim)[0]["params"]
        assert first == {"content": "agentbus: 1 unread message, latest from lead",
                         "meta": {"unread": "1"}}  # fmt: skip
        assert "secret plan" not in json.dumps(notices(shim))

        t = lead.get("/v1/threads").json()[0]["id"]
        lead.post("/v1/messages", json={"body": "two", "thread": t}).raise_for_status()
        lead.post("/v1/messages", json={"body": "three", "thread": t}).raise_for_status()
        time.sleep(3.4)  # no second notice for the unread batch, even after debounce and cooldown
        assert len(notices(shim)) == 1

        def receipt_count():
            with db(tmp_path) as conn:
                return conn.execute("SELECT count(*) FROM receipts").fetchone()[0]

        assert len(shim.call("read", compact=True)["messages"]) == 3
        wait_for(lambda: receipt_count() == 3)
        lead.post("/v1/messages", json={"body": "four", "thread": t}).raise_for_status()
        lead.post("/v1/messages", json={"body": "five", "thread": t}).raise_for_status()
        wait_for(lambda: len(notices(shim)) == 2, timeout=8)
        assert notices(shim)[1]["params"]["content"] == (
            "agentbus: 2 unread messages, latest from lead"
        )

        assert len(shim.call("read", compact=True)["messages"]) == 2
        wait_for(lambda: receipt_count() == 5)
        lead.post("/v1/messages", json={"body": "six", "thread": t}).raise_for_status()
        assert len(shim.call("read", compact=True)["messages"]) == 1
        time.sleep(3.4)
        assert len(notices(shim)) == 2

        shim.proc.stdin.close()  # type: ignore[union-attr]
        code, stderr = shim.finish()
        assert code == 0, stderr


def test_codex_push(tmp_path: Path):
    log = tmp_path / "codex-args.txt"
    fake = tmp_path / "codex"
    fake.write_text(f'#!/bin/sh\nprintf "%s|" "$@" >> {log}\necho >> {log}\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    with running_hub(tmp_path) as hub:
        env = shim_env(hub.url, BUS_PUSH="codex", BUS_CODEX_BIN=str(fake), BUS_PUSH_QUIET_S="1")
        shim = RawShim(env)
        shim.initialize()
        # Codex sends its session id in every tool call's _meta
        meta = {"threadId": "01a1-codex-session"}
        resp = shim.request(
            "tools/call", {"name": "join", "arguments": {"name": "w1"}, "_meta": meta}
        )
        assert "notifications: on (codex)" in resp["result"]["content"][0]["text"]
        lead = peer(hub.url)
        lead.post("/v1/messages", json={"body": "task", "to": "w1", "title": "a task"})
        wait_for(log.exists, timeout=8)
        assert log.read_text().splitlines() == [
            "queue|--thread|01a1-codex-session|--message|"
            "agentbus: 1 unread message, latest from lead|"
        ]
        shim.proc.stdin.close()  # type: ignore[union-attr]
        assert shim.finish()[0] == 0


def test_codex_does_not_queue_notice_for_reply_read_in_the_active_turn(tmp_path: Path):
    log = tmp_path / "queued"
    fake = tmp_path / "codex"
    fake.write_text(f"#!/bin/sh\n: > {shlex.quote(str(log))}\n")
    fake.chmod(0o700)
    with running_hub(tmp_path) as hub, closing(peer(hub.url)) as lead:
        shim = RawShim(shim_env(hub.url, BUS_PUSH="codex", BUS_CODEX_BIN=str(fake)))
        try:
            shim.initialize()
            joined = shim.request(
                "tools/call",
                {"name": "join", "arguments": {"name": "w1"}, "_meta": {"threadId": "active"}},
            )
            assert not joined["result"].get("isError")
            question = shim.call("send", to="lead", body="question")
            reply = lead.post("/v1/messages", json={"thread": question["thread"], "body": "reply"})
            reply.raise_for_status()
            time.sleep(0.6)
            messages = shim.call("read", compact=True)["messages"]
            assert [message["id"] for message in messages] == [reply.json()["message_id"]]
            assert not log.exists()
        finally:
            shim.proc.stdin.close()
            assert shim.finish()[0] == 0


def test_push_off_changes_nothing(tmp_path: Path):
    with running_hub(tmp_path) as hub:
        shim = RawShim(shim_env(hub.url))
        init = shim.request(
            "initialize",
            {"protocolVersion": "2025-11-25", "capabilities": {},
             "clientInfo": {"name": "claude-code", "version": "0"}},
        )  # fmt: skip
        assert (
            "experimental" not in init["result"]["capabilities"]
            or not init["result"]["capabilities"]["experimental"]
        )
        assert "Notifications" not in init["result"]["instructions"]
        shim.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        shim.call("join", name="developer")
        lead = peer(hub.url)
        assert {a["name"]: a for a in lead.get("/v1/agents").json()}["developer"]["push"] is None
        lead.post("/v1/messages", json={"body": "x", "to": "developer"})
        time.sleep(4)
        assert notices(shim) == []
        shim.proc.stdin.close()  # type: ignore[union-attr]
        assert shim.finish()[0] == 0


def test_claude_push_notices_messages_waiting_at_join(tmp_path: Path):
    """A message queued while the agent was offline is announced on join."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url)
        proof = compute_proof(SECRETS["laptop"], "default", "developer")
        token = http.post("/v1/join", json={"name": "developer", "proof": proof}).json()
        http.post("/v1/sessions/end", headers={"Authorization": f"Bearer {token['session_token']}"})
        lead = peer(hub.url)
        r = lead.post("/v1/messages", json={"body": "while you were out", "to": "developer",
                                            "queue": True})  # fmt: skip
        assert r.json()["recipient_active"] is False

        shim = RawShim(shim_env(hub.url, BUS_PUSH="claude", BUS_PUSH_QUIET_S="1"))
        shim.initialize()
        shim.call("join", name="developer")
        wait_for(lambda: notices(shim), timeout=8)
        assert notices(shim)[0]["params"]["content"] == (
            "agentbus: 1 unread message"  # no sender: nothing new arrived since the join
        )
        shim.proc.stdin.close()  # type: ignore[union-attr]
        assert shim.finish()[0] == 0
