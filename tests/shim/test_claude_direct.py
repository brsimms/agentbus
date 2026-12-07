"""Claude channel delivery must remain leased until the client confirms receipt."""

import json
from contextlib import closing
from pathlib import Path

import pytest

from tests.hubproc import running_hub
from tests.shim.test_push_process import notices, peer
from tests.shim.test_shim_process import RawShim, db, shim_env, wait_for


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
