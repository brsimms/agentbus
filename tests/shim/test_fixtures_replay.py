"""Replay the handshakes real clients sent: `tests/shim/fixtures/*.json` were captured from
Claude Code, Codex and the Antigravity CLI with `tools/client-probes/capture_proxy.py` and
redacted by `tools/client-probes/make_fixtures.py`. If a shim change breaks what these clients
send, this fails."""

import json
import stat
import time
from pathlib import Path

import httpx
import pytest

from agentbus.proof import compute_proof
from tests.hubproc import running_hub
from tests.shim.harness import SECRETS
from tests.shim.test_shim_process import RawShim, shim_env, wait_for

FIXTURES = Path(__file__).parent / "fixtures"
TOOLS = {
    "join", "whoami", "list_agents", "list_threads", "send", "read", "history", "search",
    "update_thread", "join_thread", "leave_thread", "put_blob", "get_blob",
}  # fmt: skip


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def replay(shim: RawShim, frames: list[dict]) -> dict:
    """Send the client's frames in order; return the responses by request id."""
    responses: dict = {}
    for frame in frames:
        shim.send(frame)
        rid = frame.get("id")
        if rid is None or frame.get("method") == "subscriptions/listen":
            continue  # notifications, and the long-lived listen stream, get no direct reply
        deadline = time.monotonic() + 15
        while rid not in responses:
            line = shim.lines.get(timeout=max(0.01, deadline - time.monotonic()))
            msg = json.loads(line)
            if "id" in msg and "method" not in msg:
                responses[msg["id"]] = msg
    return responses


def by_method(fixture: dict, method: str) -> dict:
    return next(f for f in fixture["frames"] if f.get("method") == method)


@pytest.mark.parametrize("name", ["claude-plain", "claude-push", "codex", "antigravity"])
def test_recorded_handshake_still_works(tmp_path: Path, name: str):
    fixture = load(name)
    assert fixture["version"] and fixture["captured"]  # the versions doctor compares against
    log = tmp_path / "codex-args.txt"
    fake = tmp_path / "codex"
    fake.write_text(f'#!/bin/sh\nprintf "%s|" "$@" >> {log}\necho >> {log}\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    extra = {"BUS_PUSH_QUIET_S": "1", "BUS_CODEX_BIN": str(fake)}
    if fixture["push"] != "off":
        extra["BUS_PUSH"] = fixture["push"]
    with running_hub(tmp_path) as hub:
        shim = RawShim(shim_env(hub.url, **extra))
        responses = replay(shim, fixture["frames"])

        # the handshake: whichever path this client takes, it gets what it needs
        discover = next(
            (f for f in fixture["frames"] if f.get("method") == "server/discover"), None
        )
        init = next((f for f in fixture["frames"] if f.get("method") == "initialize"), None)
        if fixture["push"] == "claude":
            assert responses[discover["id"]]["error"]["code"] == -32601  # refused: classic path
        if init is not None:
            result = responses[init["id"]]["result"]
        else:  # the 2026-07-28 path: server/discover is the handshake
            result = next(
                responses[f["id"]]["result"] for f in fixture["frames"]
                if f.get("method") == "server/discover" and "result" in responses[f["id"]]
            )  # fmt: skip
        instructions = result["instructions"]
        assert "agentbus connects you to other agents" in instructions
        assert "read(compact=true)" in instructions
        assert "timestamps or full metadata" in instructions
        assert "batch thread" in instructions
        assert "tools" in result["capabilities"]
        channel = result["capabilities"].get("experimental", {}).get("claude/channel")
        assert (channel is not None) == (fixture["push"] == "claude")

        tools = {
            t["name"]: t
            for t in responses[by_method(fixture, "tools/list")["id"]]["result"]["tools"]
        }
        assert tools.keys() >= TOOLS
        compact = tools["read"]["inputSchema"]["properties"]["compact"]
        assert compact["type"] == "boolean" and compact["default"] is False

        call = by_method(fixture, "tools/call")
        joined = responses[call["id"]]["result"]
        assert not joined.get("isError"), joined
        assert joined["structuredContent"]["name"] == call["params"]["arguments"]["name"]
        summary = joined["content"][0]["text"]
        assert ("notifications: on" in summary) == (fixture["push"] != "off")

        group = call["params"]["arguments"]["group"]
        proof = compute_proof(SECRETS["container"], group, "peer")
        with httpx.Client(base_url=hub.url) as http:
            peer = http.post("/v1/join", json={"group": group, "name": "peer", "proof": proof})
            peer.raise_for_status()
            name = joined["structuredContent"]["name"]
            sent = http.post(
                "/v1/messages",
                json={"body": "hi", "to": name},
                headers={"Authorization": f"Bearer {peer.json()['session_token']}"},
            )
            sent.raise_for_status()
        if fixture["push"] == "codex":
            # the shim learned the Codex session id from the recorded join's _meta
            thread_id = call["params"]["_meta"]["threadId"]
            wait_for(log.exists, timeout=10)
            assert f"--thread|{thread_id}|" in log.read_text()

        # Keep the captured client's metadata, including the inline protocol version when used.
        read_id = call["id"] + 1
        read = call | {
            "id": read_id,
            "params": call["params"] | {"name": "read", "arguments": {"compact": True}},
        }
        result = replay(shim, [read])[read_id]["result"]
        assert not result.get("isError"), result
        data = result["structuredContent"]
        assert data["thread"] == sent.json()["thread"]
        assert data["messages"] == [
            {"id": sent.json()["message_id"], "from": "peer", "to": name, "body": "hi"}
        ]
        assert json.loads(result["content"][1]["text"]) == data
        shim.proc.stdin.close()  # type: ignore[union-attr]
        assert shim.finish()[0] == 0
