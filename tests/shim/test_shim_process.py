"""The real `bus-shim` entry point as a subprocess, against a real hub process."""

import json
import os
import queue
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from agentbus import __version__
from agentbus.proof import compute_proof
from tests.hubproc import running_hub
from tests.shim.harness import SECRETS

SHIM = Path(sys.executable).parent / "bus-shim"


def shim_env(url: str, secret: str = SECRETS["laptop"], **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("BUS_")}
    env.update(BUS_URL=url, BUS_SECRET=secret, **extra)
    return env


def db(tmp_path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(tmp_path / "hub.sqlite")
    c.row_factory = sqlite3.Row
    return c


def wait_for(predicate, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.02)


class RawShim:
    """A bus-shim subprocess spoken to with raw JSON-RPC lines."""

    def __init__(self, env: dict[str, str], *, command: Path = SHIM) -> None:
        self.proc = subprocess.Popen(
            [command],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.lines: queue.Queue[str] = queue.Queue()
        self.stdout_lines: list[str] = []
        threading.Thread(target=self._pump, daemon=True).start()
        self.next_id = 1

    def _pump(self) -> None:
        for line in self.proc.stdout:  # type: ignore[union-attr]
            self.stdout_lines.append(line)
            self.lines.put(line)

    def send(self, msg: dict) -> None:
        self.proc.stdin.write(json.dumps(msg) + "\n")  # type: ignore[union-attr]
        self.proc.stdin.flush()  # type: ignore[union-attr]

    def start_request(self, method: str, params: dict) -> int:
        rid = self.next_id
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return rid

    def request(self, method: str, params: dict, timeout: float = 10) -> dict:
        rid = self.start_request(method, params)
        deadline = time.monotonic() + timeout
        while True:
            line = self.lines.get(timeout=max(0.01, deadline - time.monotonic()))
            msg = json.loads(line)
            if msg.get("id") == rid:
                return msg

    def initialize(self) -> None:
        resp = self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "raw", "version": "0"},
            },
        )
        assert resp["result"]["serverInfo"]["version"] == __version__
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call(self, tool: str, **args) -> dict:
        resp = self.request("tools/call", {"name": tool, "arguments": args})
        assert not resp["result"].get("isError"), resp
        return resp["result"]["structuredContent"]

    def finish(self, timeout: float = 5) -> tuple[int, str]:
        code = self.proc.wait(timeout=timeout)
        return code, self.proc.stderr.read()  # type: ignore[union-attr]


def test_refuses_to_start_without_secret(tmp_path: Path):
    env = shim_env("http://127.0.0.1:1", secret="too-short")
    p = subprocess.run([SHIM], env=env, capture_output=True, text=True, timeout=30, input="")
    assert p.returncode == 2
    assert "BUS_SECRET" in p.stderr and p.stdout == ""


@pytest.mark.parametrize("how", ["SIGTERM", "SIGINT", "SIGHUP", "stdin EOF"])
def test_shutdown_ends_hub_session(tmp_path: Path, how: str):
    """Clients signal the shim on exit; it must end its session promptly."""
    with running_hub(tmp_path) as hub:
        shim = RawShim(shim_env(hub.url))
        shim.initialize()
        shim.call("join", name="developer")
        t0 = time.monotonic()
        if how == "stdin EOF":
            shim.proc.stdin.close()  # type: ignore[union-attr]
        else:
            shim.proc.send_signal(getattr(signal, how))
        code, stderr = shim.finish()
        elapsed = time.monotonic() - t0
        assert code == 0, stderr
        assert elapsed < 2, elapsed
        row = db(tmp_path).execute("SELECT end_reason FROM sessions").fetchone()
        assert row["end_reason"] == "ended"


def test_stray_stdout_is_diverted_to_stderr(tmp_path: Path):
    """Writes to fd 1 / print() must not corrupt the MCP stream."""
    with running_hub(tmp_path) as hub:
        shim = RawShim(shim_env(hub.url, AGENTBUS_SHIM_TEST_STRAY_STDOUT="STRAY-OUTPUT"))
        shim.initialize()
        shim.call("join", name="developer")
        shim.proc.stdin.close()  # type: ignore[union-attr]
        code, stderr = shim.finish()
    assert code == 0
    assert stderr.count("STRAY-OUTPUT") == 2  # print() and os.write(1, ...)
    for line in shim.stdout_lines:
        json.loads(line)  # every stdout line is an MCP frame


def test_logs_are_json_on_stderr(tmp_path: Path):
    with running_hub(tmp_path) as hub:
        shim = RawShim(shim_env(hub.url))
        shim.initialize()
        shim.call("join", name="developer")
        shim.proc.send_signal(signal.SIGTERM)
        _, stderr = shim.finish()
    records = [json.loads(line) for line in stderr.splitlines() if line.strip()]
    assert records and all("level" in r and "msg" in r for r in records)
    assert SECRETS["laptop"] not in stderr


@pytest.mark.parametrize("compact", [False, True], ids=["full-default", "compact"])
async def test_end_to_end_with_mcp_client(tmp_path: Path, compact: bool):
    """Two real shims via the MCP SDK client: join, send, blocking read, ack after flush."""
    with running_hub(tmp_path) as hub:
        dev_params = StdioServerParameters(command=str(SHIM), env=shim_env(hub.url))
        rev_params = StdioServerParameters(
            command=str(SHIM), env=shim_env(hub.url, secret=SECRETS["container"])
        )
        async with Client(dev_params) as dev, Client(rev_params) as rev:
            r = await dev.call_tool("join", {"name": "developer", "group": "project"})
            assert r.structured_content["active_peers"] == []
            await rev.call_tool("join", {"name": "reviewer1", "group": "project"})
            body = "please review café\nInclude the result"
            sent = await dev.call_tool("send", {"body": body, "to": "reviewer1"})
            read_args = {"wait": True, "timeout_s": 10}
            if compact:
                read_args["compact"] = True
            got = await rev.call_tool("read", read_args)
            msgs = got.structured_content["messages"]
            assert [m["body"] for m in msgs] == [body]
            assert msgs[0]["id"] == sent.structured_content["message_id"]
            assert json.loads(got.content[1].text) == got.structured_content
            if compact:
                thread = got.structured_content["thread"]
                assert "thread" not in msgs[0] and "created_at" not in msgs[0]
                assert got.content[0].text == "1 unread"
            else:
                thread = msgs[0]["thread"]
                assert msgs[0]["created_at"]
                assert got.content[0].text == f"1 unread (thread {thread})"
            assert thread == sent.structured_content["thread"]

            # the shim acks after the frame left; the hub records it
            c = db(tmp_path)
            wait_for(
                lambda: (
                    c.execute("SELECT acked_at FROM deliveries").fetchone()["acked_at"] is not None
                )
            )
            assert c.execute("SELECT count(*) FROM receipts").fetchone()[0] == 1

            # reply and a blocking read on the other side
            await rev.call_tool("send", {"body": "LGTM", "thread": thread, "kind": "done"})
            back = await dev.call_tool("read", read_args)
            assert [m["kind"] for m in back.structured_content["messages"]] == ["done"]


def test_cancelled_compact_read_does_not_consume_the_next_message(tmp_path: Path):
    """A client cancel over real stdin clears the hub wait and keeps the shim usable."""
    admin = {"Authorization": "Bearer t"}
    # The hub detects a disconnected read on a fallback poll.
    with (
        running_hub(tmp_path, READ_POLL_FALLBACK_S="0.2") as hub,
        httpx.Client(base_url=hub.url) as http,
    ):
        shim = RawShim(shim_env(hub.url))
        try:
            shim.initialize()
            shim.call("join", name="developer")
            proof = compute_proof(SECRETS["container"], "default", "peer")
            joined = http.post("/v1/join", json={"name": "peer", "proof": proof})
            joined.raise_for_status()
            peer = {"Authorization": f"Bearer {joined.json()['session_token']}"}

            def listening() -> bool:
                resp = http.get("/v1/admin/agents", params={"group": "default"}, headers=admin)
                resp.raise_for_status()
                return next(a["listening"] for a in resp.json() if a["name"] == "developer")

            rid = shim.start_request(
                "tools/call",
                {"name": "read", "arguments": {"wait": True, "timeout_s": 30, "compact": True}},
            )
            wait_for(listening)
            shim.send(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": rid, "reason": "client cancelled"},
                }
            )
            wait_for(lambda: not listening())
            sent = http.post("/v1/messages", json={"body": "after cancel", "to": "developer"},
                             headers=peer)  # fmt: skip
            sent.raise_for_status()

            c = db(tmp_path)
            assert c.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0
            got = shim.call("read", compact=True)
            assert got["thread"] == sent.json()["thread"]
            assert got["messages"] == [
                {"id": sent.json()["message_id"], "body": "after cancel", "from": "peer",
                 "to": "developer"}
            ]  # fmt: skip
            wait_for(lambda: c.execute("SELECT count(*) FROM receipts").fetchone()[0] == 1)
            assert c.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 1
            assert not any(json.loads(frame).get("id") == rid for frame in shim.stdout_lines)
        finally:
            shim.proc.stdin.close()  # type: ignore[union-attr]
            code, stderr = shim.finish()
        assert code == 0, stderr


# hub restart under a waiting shim


def _await_response(shim: RawShim, rid: int, timeout: float) -> tuple[dict, float]:
    t0 = time.monotonic()
    while True:
        line = shim.lines.get(timeout=max(0.01, timeout - (time.monotonic() - t0)))
        msg = json.loads(line)
        if msg.get("id") == rid:
            return msg, time.monotonic() - t0


def _tool_text(resp: dict) -> str:
    return resp["result"]["content"][0]["text"]


def test_hub_restart_under_a_waiting_shim(tmp_path: Path):
    """The shim survives a hub restart without re-joining: sessions live in SQLite, so the
    token stays valid (one error, then read again)."""
    from tests.hubproc import free_port

    port = free_port()
    env = shim_env(f"http://127.0.0.1:{port}", BUS_HEARTBEAT_S="0.5")
    with running_hub(tmp_path, port=port) as hub:
        shim = RawShim(env)
        shim.initialize()
        shim.call("join", name="developer")
        read_args = {"name": "read", "arguments": {"wait": True, "timeout_s": 30}}
        rid = shim.start_request("tools/call", read_args)
        time.sleep(0.5)  # the read is now waiting on the hub
        hub.proc.terminate()
        # Time the response before teardown waits for other hub requests to exit.
        resp, _ = _await_response(shim, rid, timeout=2.5)
        assert resp["result"]["isError"] and "hub_restarting" in _tool_text(resp)
    # the woken read leased nothing
    assert db(tmp_path).execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0
    # ...and a send during the outage exhausts its retries and fails cleanly
    out = shim.request("tools/call", {"name": "send", "arguments": {"body": "lost?", "to": "x"}})
    assert out["result"]["isError"] and "hub_unreachable" in _tool_text(out)
    assert shim.proc.poll() is None  # the shim stays up

    with running_hub(tmp_path, port=port) as hub:
        c = db(tmp_path)
        session = c.execute("SELECT id, ended_at, last_heartbeat FROM sessions").fetchone()
        assert session["ended_at"] is None  # the session survived the restart
        before = session["last_heartbeat"]
        # a peer sends; the shim's next read gets it without re-joining
        http = httpx.Client(base_url=hub.url)
        proof = compute_proof(SECRETS["container"], "default", "peer")
        tok = http.post("/v1/join", json={"name": "peer", "proof": proof}).json()["session_token"]
        r = http.post("/v1/messages", json={"body": "after restart", "to": "developer"},
                      headers={"Authorization": f"Bearer {tok}"})  # fmt: skip
        assert r.status_code == 200, r.text  # developer counts as active again (heartbeats)
        got = shim.call("read", wait=True, timeout_s=5)
        assert [m["body"] for m in got["messages"]] == ["after restart"]
        wait_for(
            lambda: (
                db(tmp_path)
                .execute("SELECT count(*) FROM deliveries WHERE acked_at IS NOT NULL")
                .fetchone()[0]
                == 1
            )
        )
        assert db(tmp_path).execute("SELECT count(*) FROM deliveries").fetchone()[0] == 1
        # the heartbeat task survived the outage
        wait_for(lambda: db(tmp_path).execute(
            "SELECT last_heartbeat FROM sessions WHERE id = ?", (session["id"],)
        ).fetchone()[0] > before, timeout=5)  # fmt: skip
        # the same send as during the outage now succeeds (a new tool call: a fresh key)
        sent = shim.call("send", body="lost?", to="peer")
        assert sent["message_id"]
        assert (
            db(tmp_path).execute("SELECT count(*) FROM messages WHERE body = 'lost?'").fetchone()[0]
            == 1
        )
        assert (
            db(tmp_path).execute("SELECT count(*) FROM sessions").fetchone()[0] == 2
        )  # no re-join
        shim.proc.stdin.close()  # type: ignore[union-attr]
        assert shim.finish()[0] == 0
