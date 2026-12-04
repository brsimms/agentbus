"""Exercise concurrent reads, lifecycle, and framing through both shim binaries."""

import json
import signal
from contextlib import closing, contextmanager

import pytest

from tests.hubproc import running_hub
from tests.shim import test_shim_process as process
from tests.shim.test_push_process import peer


@contextmanager
def raw_shim(url, **env):
    shim = process.RawShim(process.shim_env(url, **env))
    try:
        yield shim
    finally:
        shim.proc.stdin.close()
        assert shim.finish()[0] == 0


def response(shim, request_id):
    return process._await_response(shim, request_id, timeout=5)[0]


def error(shim, tool, **arguments):
    answer = shim.request("tools/call", {"name": tool, "arguments": arguments})["result"]
    assert answer["isError"], answer
    return answer["content"][0]["text"]


@pytest.mark.parametrize("version", ["2024-11-05", "2025-06-18", "2025-11-25"])
def test_split_and_coalesced_frames(shim_binary, version):
    def frame(method, request_id=None, **params):
        result = {"jsonrpc": "2.0", "method": method}
        if request_id is not None:
            result["id"] = request_id
        if params:
            result["params"] = params
        return json.dumps(result) + "\r\n"

    with raw_shim("http://127.0.0.1:1") as shim:
        init = frame(
            "initialize",
            "initialize-id",
            protocolVersion=version,
            clientInfo={"name": "framing-replay", "version": "0"},
            capabilities={},
        )
        stdin = shim.proc.stdin
        stdin.write(init[:19])
        stdin.flush()
        stdin.write(init[19:])
        stdin.flush()
        initialized = response(shim, "initialize-id")
        assert initialized["result"]["protocolVersion"] == version
        stdin.write(
            frame("notifications/initialized") + frame("ping", 1) + frame("tools/list", "1")
        )
        stdin.flush()
        replies = [json.loads(shim.lines.get(timeout=5)) for _ in range(2)]
        assert {type(msg["id"]) for msg in replies} == {str, int}
        by_id = {msg["id"]: msg for msg in replies}
        assert by_id[1]["result"] == {}
        assert len(by_id["1"]["result"]["tools"]) == 13


def test_malformed_frame_does_not_corrupt_next_reply(rust_shim):
    with raw_shim("http://127.0.0.1:1") as shim:
        shim.initialize()
        stdin = shim.proc.stdin
        stdin.write('{"malformed" :\n')
        stdin.write('{"jsonrpc":"2.0","id":"after","method":"ping"}\n')
        stdin.flush()
        failure = json.loads(shim.lines.get(timeout=5))
        assert failure["error"]["code"] == -32700
        assert response(shim, "after")["result"] == {}


@pytest.mark.parametrize("phase", ["blocked-read", "after-flush", "after-ack"])
def test_signal_shutdown_during_delivery_lifecycle(shim_binary, tmp_path, phase):
    with running_hub(tmp_path) as hub, raw_shim(hub.url) as shim, closing(peer(hub.url)) as lead:
        shim.initialize()
        shim.call("join", name="developer")
        if phase == "blocked-read":
            shim.send(
                {
                    "jsonrpc": "2.0",
                    "id": "first",
                    "method": "tools/call",
                    "params": {"name": "read", "arguments": {"wait": True}},
                }
            )

            def waiting():
                agents = lead.get("/v1/agents").json()
                return next(agent["listening"] for agent in agents if agent["name"] == "developer")

            process.wait_for(waiting)
        else:
            sent = lead.post("/v1/messages", json={"to": "developer", "body": "delivered"}).json()
            assert shim.call("read")["messages"][0]["id"] == sent["message_id"]
            if phase == "after-ack":

                def ack_committed():
                    with process.db(tmp_path) as db:
                        return (
                            db.execute(
                                "SELECT count(*) FROM deliveries WHERE acked_at IS NOT NULL"
                            ).fetchone()[0]
                            == 1
                        )

                process.wait_for(ack_committed)

        shim.proc.send_signal(signal.SIGTERM)
        code, stderr = shim.finish(timeout=2)
        assert code == 0, stderr
        with process.db(tmp_path) as db:
            reason = db.execute(
                """SELECT s.end_reason FROM sessions s
                   JOIN identities i ON i.id = s.identity_id WHERE i.name = 'developer'"""
            ).fetchone()
            assert reason["end_reason"] == "ended"
            settlements = db.execute("SELECT acked_at, cancelled_at FROM deliveries").fetchall()
        if phase == "blocked-read":
            assert settlements == []
            sent = lead.post(
                "/v1/messages", json={"to": "developer", "body": "later", "queue": True}
            )
            assert sent.is_success, sent.text
            with raw_shim(hub.url) as resumed:
                resumed.initialize()
                resumed.call("join", name="developer")
                assert resumed.call("read")["messages"][0]["body"] == "later"
        else:
            [settlement] = settlements
            acked = settlement["acked_at"] is not None
            assert acked != (settlement["cancelled_at"] is not None)
            if phase == "after-ack":
                assert acked
            # Seeing the frame does not imply the hub committed its ack. Shut down in the
            # race and check that a cancelled delivery can still be received after rejoining.
            with raw_shim(hub.url) as resumed:
                resumed.initialize()
                resumed.call("join", name="developer")
                messages = resumed.call("read")["messages"]
                assert [m["id"] for m in messages] == ([] if acked else [sent["message_id"]])


@pytest.mark.parametrize("profile", ["hub-cap", "read-only", "replacement"])
def test_session_settings_and_identity(shim_binary, tmp_path, profile):
    with running_hub(tmp_path, READ_HARD_CAP_S="1") as hub:
        env = {"BUS_DEFAULT_GROUP": "coverage", "BUS_CLIENT_TIMEOUT_S": "30"}
        with raw_shim(hub.url, **env) as shim:
            shim.initialize()
            joined = shim.call("join", name="developer", read_only=profile == "read-only")
            assert joined["group"] == "coverage" and "session_token" not in joined
            assert shim.call("whoami")["group"] == "coverage"
            if profile == "hub-cap":
                empty = shim.call("read", wait=True, timeout_s=10)
                assert empty["wait_s"] == 1 and empty["timed_out"]
                assert empty["clamped_by"] == "hub's read cap (1s)"
            elif profile == "read-only":
                assert "read_only" in error(shim, "read", wait=True)
                assert shim.call("history") == {"messages": [], "has_more": False}
            else:
                with raw_shim(hub.url, **env) as replacement:
                    replacement.initialize()
                    replacement.call("join", name="developer")
                    assert "session_replaced" in error(shim, "whoami")
                    assert "already_joined" in error(replacement, "join", name="other")
                    assert replacement.call("join", name="other", switch=True)["name"] == "other"


def test_codex_notice_keeps_join_target_across_other_tools(shim_binary, tmp_path):
    stub = tmp_path / "queue"
    captured = tmp_path / "argv"
    staged = captured.with_suffix(".tmp")
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{staged}" && mv "{staged}" "{captured}"\n')
    stub.chmod(0o700)
    with (
        running_hub(tmp_path) as hub,
        raw_shim(
            hub.url, BUS_PUSH="codex", BUS_CODEX_BIN=str(stub), BUS_PUSH_QUIET_S="0.2"
        ) as shim,
        closing(peer(hub.url)) as lead,
    ):
        shim.initialize()
        joined = shim.request(
            "tools/call",
            {
                "name": "join",
                "arguments": {"name": "developer"},
                "_meta": {"x-codex-turn-metadata": {"thread_id": "owner"}},
            },
        )
        assert not joined["result"].get("isError"), joined
        shim.call("join", name="developer")
        shim.request("tools/call", {"name": "whoami", "_meta": {"threadId": "other-tool-thread"}})
        posted = lead.post("/v1/messages", json={"to": "developer", "body": "never show this"})
        assert posted.is_success, posted.text
        process.wait_for(captured.exists, timeout=8)
        *target, notice = captured.read_text().splitlines()
        assert target == ["queue", "--thread", "owner", "--message"]
        assert notice in {
            "agentbus: 1 unread message",
            "agentbus: 1 unread message, latest from lead",
        }


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("BUS_PUSH", "manual"),
        ("BUS_HEARTBEAT_S", "nan"),
        ("BUS_CLIENT_TIMEOUT_S", "-1"),
        ("BUS_PUSH_INTERVAL_S", "0"),
        ("BUS_FILE_ROOTS", ":"),
    ],
)
def test_invalid_settings_refuse_startup(shim_binary, key, value):
    import subprocess

    env = process.shim_env("http://127.0.0.1:1", **{key: value})
    result = subprocess.run([process.SHIM], env=env, check=False, capture_output=True, input=b"")
    assert result.returncode == 2
    assert not result.stdout and key.encode() in result.stderr
    assert env["BUS_SECRET"].encode() not in result.stderr


def test_blob_windows_match_python_byte_cursor(shim_binary, tmp_path):
    from agentbus.shim.server import decode_window

    data = "🎉aá✓".encode() + b"\xe2\x82q\x80" + "z𐍈".encode() + b"\xf0\x9f"
    file = tmp_path / "paged.txt"
    file.write_bytes(data)
    with running_hub(tmp_path) as hub, raw_shim(hub.url, BUS_FILE_ROOTS=str(tmp_path)) as shim:
        shim.initialize()
        assert "not_joined" in error(shim, "whoami")
        shim.call("join", name="developer")
        blob = shim.call("put_blob", path=str(file), mime="text/plain")["blob_id"]
        for offset in range(len(data) + 2):
            for max_chars in (1, 2, 5):
                window = data[offset : offset + max_chars * 4]
                text, consumed = decode_window(
                    window, max_chars, at_end=offset + len(window) >= len(data)
                )
                page = shim.call("get_blob", blob_id=blob, offset=offset, max_chars=max_chars)
                assert page == {
                    "content": text,
                    "mime": "text/plain",
                    "size": len(data),
                    "offset": offset,
                    "returned": len(text),
                    "next_offset": offset + consumed,
                    "truncated": offset + consumed < len(data),
                }
        assert "bad_arguments" in error(shim, "get_blob", blob_id=blob, offset=-1)
        assert "bad_arguments" in error(shim, "get_blob", blob_id=blob, max_chars=0)


def test_compact_read_sends_smaller_wire_results_through_both_shims(shim_binary, tmp_path):
    with (
        running_hub(tmp_path) as hub,
        raw_shim(hub.url) as compact_reader,
        raw_shim(hub.url) as full_reader,
        closing(peer(hub.url)) as lead,
    ):
        compact_reader.initialize()
        compact_reader.call("join", name="compact-reader")
        full_reader.initialize()
        full_reader.call("join", name="full-reader")
        message = "Please review the release notes and flag corrections before publishing."
        first = lead.post("/v1/messages", json={"to": "compact-reader", "body": message})
        first.raise_for_status()
        thread = first.json()["thread"]
        full_reader.call("join_thread", thread=thread)
        for _ in range(19):
            sent = lead.post("/v1/messages", json={"thread": thread, "body": message})
            sent.raise_for_status()

        def read(shim, **arguments):
            result = shim.request("tools/call", {"name": "read", "arguments": arguments})["result"]
            assert not result.get("isError"), result
            data = result["structuredContent"]
            assert json.loads(result["content"][1]["text"]) == data
            return result

        compact = read(compact_reader, compact=True, wait=True, timeout_s=5)
        full = read(full_reader, wait=True, timeout_s=5)
        a, b = compact["structuredContent"], full["structuredContent"]
        assert a["thread"] == thread and "thread" not in b
        for field in ("has_more", "timed_out", "unread_elsewhere", "wait_s"):
            assert a[field] == b[field]
        assert a["wait_s"] == 5
        assert len(a["messages"]) == len(b["messages"]) == 20
        assert a["messages"][0]["to"] == b["messages"][0]["to"] == "compact-reader"
        for small, original in zip(a["messages"], b["messages"], strict=True):
            assert set(small) <= {"id", "from", "body", "to"}
            assert original["thread"] == thread and original["created_at"]
            assert {key: original[key] for key in small} == small
        assert len(json.dumps(compact, separators=(",", ":"))) < len(
            json.dumps(full, separators=(",", ":"))
        )


@pytest.mark.parametrize(
    ("client_timeout", "hub_cap", "reason"),
    [
        ("30", "1", "hub's read cap (1s)"),
        ("16", "15", "client tool timeout (BUS_CLIENT_TIMEOUT_S=16)"),
    ],
)
def test_compact_filtered_wait_keeps_other_threads_unread(
    shim_binary, tmp_path, client_timeout, hub_cap, reason
):
    with (
        running_hub(tmp_path, READ_HARD_CAP_S=hub_cap) as hub,
        raw_shim(hub.url, BUS_CLIENT_TIMEOUT_S=client_timeout) as reader,
        closing(peer(hub.url)) as lead,
    ):
        reader.initialize()
        reader.call("join", name="developer")

        def send(body):
            sent = lead.post("/v1/messages", json={"to": "developer", "body": body})
            sent.raise_for_status()
            return sent.json()

        target = send("Read this first")
        assert (
            reader.call("read", thread=target["thread"])["messages"][0]["id"]
            == (target["message_id"])
        )
        other = send("新しいスレッド 👋")
        filtered = reader.request(
            "tools/call",
            {
                "name": "read",
                "arguments": {
                    "compact": True,
                    "wait": True,
                    "timeout_s": 20,
                    "thread": target["thread"],
                },
            },
        )["result"]
        assert not filtered.get("isError"), filtered
        assert filtered["structuredContent"] == {
            "messages": [],
            "has_more": False,
            "timed_out": True,
            "unread_elsewhere": 1,
            "wait_s": 1,
            "clamped_by": reason,
        }
        assert filtered["content"][0]["text"] == (
            f"no messages (waited 1s; asked for 20s, capped by the {reason}); "
            "1 unread in other threads"
        )
        assert json.loads(filtered["content"][1]["text"]) == filtered["structuredContent"]

        unread = reader.call("read", compact=True, thread=other["thread"])
        assert unread == {
            "thread": other["thread"],
            "messages": [
                {
                    "id": other["message_id"],
                    "from": "lead",
                    "to": "developer",
                    "body": "新しいスレッド 👋",
                }
            ],
            "has_more": False,
            "timed_out": False,
            "unread_elsewhere": 0,
        }
        assert reader.call("read", compact=True)["messages"] == []
