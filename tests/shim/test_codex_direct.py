"""Direct Codex wake delivery over a local App Server socket and a real AgentBus hub."""

import asyncio
import json
import stat
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from websockets.asyncio.server import unix_serve

from agentbus import __version__
from tests.hubproc import running_hub
from tests.shim.test_push_process import peer
from tests.shim.test_shim_process import RawShim, db, shim_env, wait_for


@pytest.mark.parametrize(
    "mode", [
        "idle", "late_receipt", "busy", "unloaded", "busy_on_resume", "missing_socket",
        "public_directory", "rejected", "wrong_thread", "wrong_turn", "wrong_payload", "lost",
    ],
)  # fmt: skip
async def test_direct_codex_handoff(tmp_path: Path, mode: str):
    launch_log = tmp_path / "queue.txt"
    fake = tmp_path / "codex"
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{launch_log}"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    attach = asyncio.Event()
    pending = asyncio.Future()
    thread_id = "01a1-codex-session"
    no_attach = {"busy", "unloaded", "busy_on_resume", "missing_socket", "public_directory"}

    async def app_server(ws):
        async for frame in ws:
            rpc = json.loads(frame)
            if "id" not in rpc:
                continue
            response = {"id": rpc["id"]}
            if rpc["method"] == "initialize":
                assert rpc["params"]["clientInfo"]["version"] == __version__
                response["result"] = {}
            elif rpc["method"] == "thread/read":
                assert rpc["params"] == {"threadId": thread_id, "includeTurns": False}
                kind = {"busy": "active", "unloaded": "notLoaded"}.get(mode, "idle")
                response["result"] = {"thread": {"id": thread_id, "status": {"type": kind}}}
            elif rpc["method"] == "thread/resume":
                assert rpc["params"] == {"threadId": thread_id, "excludeTurns": True}
                kind = "active" if mode == "busy_on_resume" else "idle"
                response["result"] = {"thread": {"id": thread_id, "status": {"type": kind}}}
            else:
                assert rpc["method"] == "turn/start"
                assert rpc["params"]["threadId"] == thread_id
                pending.set_result(rpc["params"])
                await attach.wait()
                if mode == "lost":
                    await ws.close()
                    return
                if mode == "rejected":
                    response["error"] = {"code": -32602, "message": "rejected"}
                else:
                    response["result"] = {"turn": {"id": "turn-1"}}
                    item = rpc["params"]["toolOutput"] | {"type": "functionCallOutput"}
                    if mode == "wrong_payload":
                        item["output"] = "a different batch"
                    # The event may race the RPC response.
                    if mode == "late_receipt":
                        await ws.send(json.dumps(response))
                    await ws.send(
                        json.dumps(
                            {
                                "method": "item/completed",
                                "params": {
                                    "threadId": "other" if mode == "wrong_thread" else thread_id,
                                    "turnId": "other" if mode == "wrong_turn" else "turn-1",
                                    "item": item,
                                },
                            }
                        )
                    )
                    if mode == "late_receipt":
                        continue
            await ws.send(json.dumps(response))

    def receipt_count():
        with closing(db(tmp_path)) as conn:
            return conn.execute("SELECT count(*) FROM receipts").fetchone()[0]

    def send_sample(url):
        with closing(peer(url)) as lead:
            response = lead.post("/v1/messages", json={"body": "sample π", "to": "w1"})
            response.raise_for_status()
            return response.json()

    with TemporaryDirectory(prefix="ab-codex-", dir="/tmp") as socket_dir:
        endpoint = Path(socket_dir) / "app.sock"
        if mode == "public_directory":
            endpoint.parent.chmod(0o777)
        configured_path = (
            endpoint.with_name("missing.sock") if mode == "missing_socket" else endpoint
        )
        async with unix_serve(app_server, str(endpoint)):
            with running_hub(tmp_path) as hub:
                shim = RawShim(
                    shim_env(
                        hub.url,
                        BUS_PUSH="codex",
                        BUS_CODEX_BIN=str(fake),
                        BUS_CODEX_APP_SERVER_SOCKET=str(configured_path),
                    )
                )
                try:
                    shim.initialize()
                    response = shim.request(
                        "tools/call",
                        {
                            "name": "join",
                            "arguments": {"name": "w1"},
                            "_meta": {"threadId": thread_id},
                        },
                    )
                    assert not response["result"].get("isError"), response
                    message = send_sample(hub.url)
                    if mode not in no_attach:
                        trigger = await asyncio.wait_for(pending, timeout=6)
                        assert trigger["input"] == []
                        tool_output = trigger["toolOutput"]
                        assert tool_output["name"] == "agentbus_inbox"
                        assert tool_output["retain"] is True
                        data = json.loads(tool_output["output"])
                        assert data["messages"] == [
                            {
                                "id": message["message_id"],
                                "body": "sample π",
                                "from": "lead",
                                "to": "w1",
                            }
                        ]
                        assert data["thread"] == message["thread"]
                        assert receipt_count() == 0
                        attach.set()
                    if mode in {"idle", "late_receipt"}:
                        await asyncio.to_thread(wait_for, lambda: receipt_count() == 1)
                        assert not launch_log.exists()
                        assert shim.call("read", compact=True)["messages"] == []
                    else:
                        await asyncio.to_thread(wait_for, launch_log.exists)
                        if mode in no_attach:
                            assert not pending.done()
                        args = launch_log.read_text().splitlines()
                        assert "sample" not in "\n".join(args)
                        if mode in {"missing_socket", "public_directory"}:
                            assert "--remote" not in args
                        else:
                            assert args[args.index("--remote") + 1] == f"unix://{endpoint}"
                        assert receipt_count() == 0
                        assert (
                            shim.call("read", compact=True)["messages"][0]["id"]
                            == (message["message_id"])
                        )
                finally:
                    attach.set()
                    shim.proc.stdin.close()
                    code, stderr = await asyncio.to_thread(shim.finish)
                    assert code == 0, stderr
