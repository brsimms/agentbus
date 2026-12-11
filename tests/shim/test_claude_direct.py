"""Claude channel delivery must remain leased until the client confirms receipt."""

import json
import shlex
import time
from contextlib import closing
from pathlib import Path

import pytest

from agentbus.cli.install import launcher_script
from tests.hubproc import running_hub
from tests.shim.test_push_process import PEER_SECRET, notices, peer
from tests.shim.test_shim_process import SHIM, RawShim, db, shim_env, wait_for


def test_default_claude_launcher_keeps_messages_readable_while_client_is_busy(tmp_path: Path):
    launcher = tmp_path / "claude-bus"
    launcher.write_text(launcher_script("bus", 600))
    launcher.chmod(0o700)
    # Stand in for a Claude process that starts the shim but cannot confirm a channel event.
    claude = tmp_path / "claude"
    claude.write_text(f"#!/bin/sh\nexec {shlex.quote(str(SHIM))}\n")
    claude.chmod(0o700)

    with running_hub(tmp_path) as hub:
        env = shim_env(hub.url)
        env["PATH"] = f"{tmp_path}:{env['PATH']}"
        shim = RawShim(env, command=launcher)
        try:
            shim.initialize()
            shim.call("join", name="w1")
            with closing(peer(hub.url)) as lead:
                sent = lead.post("/v1/messages", json={"body": "busy session reply", "to": "w1"})
                sent.raise_for_status()
            wait_for(lambda: notices(shim))
            assert [frame["params"]["meta"] for frame in notices(shim)] == [{"unread": "1"}]
            assert "busy session reply" not in notices(shim)[0]["params"]["content"]
            messages = shim.call("read", compact=True)["messages"]
            assert [message["id"] for message in messages] == [sent.json()["message_id"]]
        finally:
            shim.proc.stdin.close()
            code, stderr = shim.finish()
            assert code == 0, stderr


def test_claude_can_read_queued_messages_after_join_before_direct_delivery(tmp_path: Path):
    with running_hub(tmp_path) as hub, closing(peer(hub.url)) as lead:
        with closing(peer(hub.url, "w1")) as previous:
            previous.post("/v1/sessions/end").raise_for_status()
        sent = lead.post("/v1/messages", json={"body": "while offline", "to": "w1", "queue": True})
        sent.raise_for_status()
        shim = RawShim(shim_env(hub.url, PEER_SECRET, BUS_PUSH="claude", BUS_CLAUDE_DIRECT="1"))
        try:
            shim.initialize()
            shim.call("join", name="w1")
            time.sleep(0.6)
            messages = shim.call("read", compact=True)["messages"]
            assert [message["id"] for message in messages] == [sent.json()["message_id"]]
            assert not notices(shim)
        finally:
            shim.proc.stdin.close()
            assert shim.finish()[0] == 0


@pytest.mark.parametrize("confirm", [True, False])
def test_direct_claude_delivery(tmp_path: Path, confirm: bool):
    def receipts():
        with closing(db(tmp_path)) as conn:
            return conn.execute("SELECT count(*) FROM receipts").fetchone()[0]

    with running_hub(tmp_path) as hub:
        shim = RawShim(shim_env(hub.url, BUS_PUSH="claude", BUS_CLAUDE_DIRECT="1"))
        try:
            shim.initialize()
            shim.call("join", name="w1")
            with closing(peer(hub.url)) as lead:
                sent = lead.post("/v1/messages", json={"body": "hello </channel> π", "to": "w1"})
                sent.raise_for_status()
            message = sent.json()
            wait_for(lambda: notices(shim))
            frame = notices(shim)[0]["params"]
            delivery = frame["meta"]["delivery_id"]
            assert "</channel>" not in frame["content"]
            assert json.loads(frame["content"])["messages"][0]["body"] == "hello </channel> π"
            assert receipts() == 0
            assert shim.call("read", compact=True)["messages"] == []
            wrong = shim.request("tools/call", {"name": "confirm_delivery", "arguments": {
                "delivery_id": "other-delivery",
            }})  # fmt: skip
            assert wrong["result"]["isError"]
            assert receipts() == 0
            if confirm:
                result = shim.call("confirm_delivery", delivery_id=delivery)
                assert result == {"acknowledged": True}
                assert receipts() == 1
                assert len(notices(shim)) == 1
            else:
                wait_for(lambda: len(notices(shim)) == 2, timeout=15)
                fallback = notices(shim)[1]["params"]
                assert fallback["content"].startswith("agentbus: 1 unread message")
                assert "hello" not in fallback["content"]
                assert receipts() == 0
                assert shim.call("read", compact=True)["messages"][0]["id"] == message["message_id"]
        finally:
            shim.proc.stdin.close()
            code, stderr = shim.finish()
            assert code == 0, stderr
