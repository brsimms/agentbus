"""Exercise the process boundary with repeatable hub failures and file-system races."""

import hashlib
import json
import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue
from urllib.parse import urlsplit

import pytest

from tests.shim import test_shim_process as process
from tests.shim.test_push_process import notices

HEALTH = {"read_hard_cap_s": 540, "delivery_lease_s": 60}
JOINED = {
    "group": "default",
    "name": "developer",
    "active_peers": [],
    "session_token": "stub-session-token",
    "read_only": False,
}
BLOB = b"binary\x00\x01"
BLOB_ID = "b_scripted"
BLOB_URL = f"/v1/blobs/{BLOB_ID}"
BLOB_META = {
    "mime": "application/octet-stream",
    "size": len(BLOB),
    "sha256": hashlib.sha256(BLOB).hexdigest(),
}


@contextmanager
def hub_server(route, *, stream=None):
    """Send JSON, raw bytes, or a truncated response when the body length is overridden."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def handle_request(self):
            path = urlsplit(self.path).path
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if (self.command, path) == ("GET", "/v1/stream") and stream is not None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                stream(self.wfile)
                return
            if (self.command, path) == ("GET", "/v1/health"):
                status, data, length = 200, HEALTH, None
            elif (self.command, path) == ("POST", "/v1/join"):
                status, data, length = 200, JOINED, None
            elif (self.command, path) == ("POST", "/v1/sessions/end"):
                status, data, length = 200, {"ok": True}, None
            else:
                status, data, length = route(self.command, path, self.headers, body)
            if isinstance(data, bytes):
                content, mime = data, "application/octet-stream"
            else:
                content, mime = json.dumps(data).encode(), "application/json"
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(length if length is not None else len(content)))
            self.end_headers()
            self.wfile.write(content)
            if length is not None:
                self.connection.shutdown(socket.SHUT_WR)

        do_GET = do_POST = handle_request

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=5)


@contextmanager
def joined_shim(url, **env):
    shim = process.RawShim(process.shim_env(url, **env))
    try:
        shim.initialize()
        shim.call("join", name="developer")
        yield shim
    finally:
        shim.proc.stdin.close()
        assert shim.finish()[0] == 0


def result(shim, name, **arguments):
    return shim.request("tools/call", {"name": name, "arguments": arguments})["result"]


@pytest.mark.parametrize("failure", ["busy", "truncated", "forbidden"])
def test_send_retry_contract(shim_binary, failure):
    received = Queue()

    def route(method, path, headers, body):
        if (method, path) != ("POST", "/v1/messages"):
            return 404, {"error": "unexpected_request"}, None
        received.put((headers["Idempotency-Key"], headers["Authorization"], json.loads(body)))
        if received.qsize() == 1:
            if failure == "busy":
                return 503, {"error": "busy"}, None
            if failure == "truncated":
                return 200, b'{"message_id":', 128
            return 403, {"error": "read_only"}, None
        return 200, {"message_id": "m_scripted", "thread": "t_scripted", "seq": 8}, None

    with hub_server(route) as url, joined_shim(url) as shim:
        answer = result(shim, "send", to="reviewer", body="one logical send")
        if failure == "forbidden":
            assert answer["isError"] and "read_only" in answer["content"][0]["text"]
            assert received.qsize() == 1
        else:
            assert not answer.get("isError"), answer
            assert answer["structuredContent"] == {
                "message_id": "m_scripted",
                "thread": "t_scripted",
            }
            assert received.qsize() == 2
        key, token, body = received.get_nowait()
        assert key and token == "Bearer stub-session-token"
        assert body == {"body": "one logical send", "refs": [], "to": "reviewer"}
        if failure != "forbidden":
            assert received.get_nowait() == (key, token, body)


@pytest.mark.parametrize("failure", ["hash", "create", "swap-root", "swap-ancestor", "dangling"])
def test_download_rejects_changed_destination(shim_binary, tmp_path, failure):
    parent = tmp_path / "approved"
    root = parent / "root"
    root.mkdir(parents=True)
    outside = tmp_path / "unapproved"
    (outside / "root").mkdir(parents=True)
    dest = root / "copy.bin"
    if failure == "dangling":
        dest.symlink_to(outside / "missing.bin")
    downloads = Queue()

    def route(method, path, _headers, _body):
        if (method, path) == ("GET", f"{BLOB_URL}/meta"):
            return 200, BLOB_META, None
        if (method, path) != ("GET", BLOB_URL):
            return 404, {"error": "unexpected_request"}, None
        downloads.put(path)
        if failure == "create":
            dest.write_bytes(b"keep this file")
        if failure.startswith("swap-"):
            directory = root if failure == "swap-root" else parent
            target = outside / "root" if failure == "swap-root" else outside
            directory.rename(directory.with_name(f"{directory.name}-moved"))
            directory.symlink_to(target)
        return 200, b"wrong hash" if failure == "hash" else BLOB, None

    with hub_server(route) as url, joined_shim(url, BUS_FILE_ROOTS=str(root)) as shim:
        answer = result(shim, "get_blob", blob_id=BLOB_ID, save_to=str(dest))
        errors = {
            "hash": "blob_corrupt",
            "create": "file_exists",
            "swap-root": "path_outside_roots",
            "swap-ancestor": "path_outside_roots",
            "dangling": "file_exists",
        }
        assert answer["isError"] and errors[failure] in answer["content"][0]["text"]
    assert downloads.qsize() == (0 if failure == "dangling" else 1)
    assert not list(outside.rglob("*.bin"))
    if failure == "create":
        assert dest.read_bytes() == b"keep this file"
    else:
        assert not dest.exists()


def test_file_roots_accept_two_resolved_locations(shim_binary, tmp_path):
    primary = tmp_path / "primary"
    secondary = tmp_path / "secondary"
    primary.mkdir()
    secondary.mkdir()
    alias = primary / "alias"
    alias.symlink_to(secondary)
    source = secondary / "payload.bin"
    source.write_bytes(BLOB)
    uploads = Queue()

    def route(method, path, headers, body):
        if (method, path) == ("POST", "/v1/blobs"):
            uploads.put((headers["X-Blob-Name"], body))
            return 200, {"blob_id": BLOB_ID, "size": len(BLOB)}, None
        if (method, path) == ("GET", f"{BLOB_URL}/meta"):
            return 200, BLOB_META, None
        return 404, {"error": "unexpected_request"}, None

    roots = f"{primary}:{secondary}"
    with hub_server(route) as url, joined_shim(url, BUS_FILE_ROOTS=roots) as shim:
        assert shim.call("put_blob", path=str(alias / source.name))["size"] == len(BLOB)
        assert shim.call("get_blob", blob_id=BLOB_ID) == {
            "mime": "application/octet-stream",
            "size": len(BLOB),
            "saved_to": None,
        }
    assert uploads.get_nowait() == (source.name, BLOB)


def test_incomplete_inbox_response_is_not_retried(shim_binary):
    calls = Queue()

    def route(method, path, headers, _body):
        calls.put((method, path, headers["Authorization"]))
        return 200, b'{"delivery_id":', 128

    with hub_server(route) as url, joined_shim(url) as shim:
        answer = result(shim, "read")
        assert answer["isError"] and "hub_unreachable" in answer["content"][0]["text"]
    assert calls.qsize() == 1
    assert calls.get_nowait() == ("GET", "/v1/inbox", "Bearer stub-session-token")


def test_ack_retries_after_truncated_response(shim_binary):
    acks = Queue()
    first = threading.Event()
    delivery = "scripted-delivery"

    def route(method, path, headers, _body):
        if (method, path) == ("GET", "/v1/inbox"):
            return (
                200,
                {
                    "messages": [{"id": "m_1", "thread": "t_1", "seq": 7}],
                    "delivery_id": delivery,
                    "has_more": False,
                    "timed_out": False,
                },
                None,
            )
        if (method, path) == ("POST", f"/v1/deliveries/{delivery}/ack"):
            acks.put(headers["Authorization"])
            if not first.is_set():
                first.set()
                return 200, b'{"ok":', 64
            return 200, {"ok": True}, None
        return 404, {"error": "unexpected_request"}, None

    with hub_server(route) as url, joined_shim(url) as shim:
        answer = shim.call("read")
        assert answer["messages"] == [{"id": "m_1", "thread": "t_1"}]
        assert [acks.get(timeout=5) for _ in range(2)] == ["Bearer stub-session-token"] * 2
    assert acks.empty()


def test_compact_read_wire_preserves_mixed_thread_reply_context(shim_binary):
    first = {
        "id": "m_first",
        "group": "default",
        "thread": "t_first",
        "from": "reviewer",
        "to": "developer",
        "kind": "review",
        "body": 'Relecture 👩🏽‍💻\nUse "café" and 東京.\tCheck C:\\docs.',
        "refs": ["b_diff", "b_receipt"],
        "created_at": "2026-12-05T01:02:03.000Z",
        "seq": 33,
    }
    second = {
        "id": "m_second",
        "group": "default",
        "thread": "t_other",
        "from": "helper",
        "to": None,
        "kind": None,
        "body": "確認しました",
        "refs": [],
        "created_at": "2026-12-05T01:02:04.000Z",
        "seq": 34,
    }
    flags = {"has_more": True, "timed_out": False, "unread_elsewhere": 0}

    def route(method, path, _headers, _body):
        assert (method, path) == ("GET", "/v1/inbox")
        return 200, {"messages": [first, second], **flags}, None

    with hub_server(route) as url, joined_shim(url) as shim:
        implicit = result(shim, "read")
        explicit = result(shim, "read", compact=False)
        compact = result(shim, "read", compact=True)

    assert implicit == explicit
    assert implicit["structuredContent"] == {
        "messages": [
            {key: value for key, value in row.items() if key != "seq"} for row in (first, second)
        ],
        **flags,
    }
    assert implicit["content"][0]["text"] == "2 unread (thread t_first, t_other, more remain)"
    expected = {
        "messages": [
            {key: first[key] for key in ("id", "from", "body", "to", "kind", "refs", "thread")},
            {key: second[key] for key in ("id", "from", "body", "thread")},
        ],
        **flags,
    }
    assert compact["structuredContent"] == expected
    assert compact["content"][0]["text"] == "2 unread, more remain"
    assert compact["content"][1]["text"] == json.dumps(
        expected, ensure_ascii=False, separators=(",", ":")
    )


@pytest.mark.parametrize("action", ["ack", "cancel"])
def test_compact_delivery_waits_for_stdout_flush(shim_binary, monkeypatch, action):
    from queue import Empty

    # Stop draining stdout mid-frame. This batch fits the hub limits and exceeds pipe capacity.
    body = "x" * 12_000
    rows = [
        {"id": f"m_{i}", "thread": "t_first", "from": "reviewer", "body": body} for i in range(100)
    ]
    first_byte = threading.Event()
    release_stdout = threading.Event()
    settlements = Queue()

    def pump(shim):
        for _ in range(2):
            shim.lines.put(shim.proc.stdout.readline())  # initialize and join
        prefix = shim.proc.stdout.read(1)
        first_byte.set()
        if release_stdout.wait(timeout=10) and prefix:
            shim.lines.put(prefix + shim.proc.stdout.readline())
        for line in shim.proc.stdout:
            shim.lines.put(line)

    monkeypatch.setattr(process.RawShim, "_pump", pump)

    def route(method, path, headers, _body):
        if (method, path) == ("GET", "/v1/inbox"):
            return (
                200,
                {
                    "messages": rows,
                    "delivery_id": "compact-delivery",
                    "has_more": False,
                    "timed_out": False,
                    "unread_elsewhere": 0,
                },
                None,
            )
        assert path.startswith("/v1/deliveries/compact-delivery/")
        settlements.put((method, path.rsplit("/", 1)[-1], headers["Authorization"]))
        return 200, {"ok": True}, None

    with hub_server(route) as url, joined_shim(url) as shim:
        try:
            shim.send(
                {
                    "jsonrpc": "2.0",
                    "id": "pending",
                    "method": "tools/call",
                    "params": {"name": "read", "arguments": {"compact": True, "limit": 100}},
                }
            )
            assert first_byte.wait(timeout=5), "shim did not start writing compact result"
            if action == "cancel":
                shim.send(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/cancelled",
                        "params": {"requestId": "pending"},
                    }
                )
                assert settlements.get(timeout=5) == ("POST", "cancel", "Bearer stub-session-token")
            else:
                with pytest.raises(Empty):
                    settlements.get(timeout=0.15)
        finally:
            release_stdout.set()

        if action == "ack":
            reply, _ = process._await_response(shim, "pending", timeout=5)
            data = reply["result"]["structuredContent"]
            assert data["thread"] == "t_first"
            assert data["messages"] == [
                {"id": row["id"], "from": "reviewer", "body": body} for row in rows
            ]
            assert settlements.get(timeout=5) == ("POST", "ack", "Bearer stub-session-token")
    assert settlements.empty()


@pytest.fixture
def scripted_sse():
    connections = Queue()

    def stream(output):
        events = Queue()
        connections.put(events)
        for frame in iter(lambda: events.get(timeout=15), None):
            name, data = frame
            output.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
            output.flush()

    return stream, connections


def test_rust_push_rearms_on_own_drain_and_reconnect(rust_shim, scripted_sse):
    """Exercise real stdio against a controlled SSE stream and unread snapshot."""
    stream, connections = scripted_sse
    checks = Queue()
    unread = 0

    def route(method, path, _headers, _body):
        assert (method, path) == ("GET", "/v1/threads")
        snapshot = unread
        checks.put(snapshot)
        return 200, [{"unread_count": snapshot}], None

    def deliver(events, identity, total, leased=0):
        events.put(("delivery", {"identity": identity, "unread": total, "leased": leased}))

    with hub_server(route, stream=stream) as url, joined_shim(url, BUS_PUSH="claude") as shim:
        events = connections.get(timeout=5)
        try:
            events.put(("hello", {}))
            assert checks.get(timeout=7) == 0
            assert notices(shim) == []

            start = time.monotonic()
            unread = 1
            deliver(events, "developer", unread)  # a membership can change unread, without inbox
            process.wait_for(lambda: len(notices(shim)) == 1, timeout=7)
            assert time.monotonic() - start >= 2.8
            assert notices(shim)[0]["params"] == {
                "content": "agentbus: 1 unread message",
                "meta": {"unread": "1"},
            }

            # An unrelated identity draining must not rearm our still-unread burst.
            deliver(events, "other", 0)
            unread = 2
            events.put(("inbox", {"from": "lead", "body": "private payload"}))
            deadline = time.monotonic() + 3.3
            while time.monotonic() < deadline:
                assert len(notices(shim)) == 1
                time.sleep(0.05)

            unread = 0
            deliver(events, "developer", 0)
            unread = 1
            deliver(events, "developer", 1)
            events.put(("inbox", {"from": "helper"}))
            process.wait_for(lambda: len(notices(shim)) == 2, timeout=7)
            assert notices(shim)[1]["params"]["content"] == (
                "agentbus: 1 unread message, latest from helper"
            )

            events.put(None)
            events = connections.get(timeout=5)
            events.put(("hello", {}))
            process.wait_for(lambda: len(notices(shim)) == 3, timeout=7)
            assert notices(shim)[2]["params"]["content"] == "agentbus: 1 unread message"
            assert "private payload" not in json.dumps(notices(shim))
        finally:
            events.put(None)


def test_rust_push_supersedes_an_in_flight_check_on_drain(rust_shim, scripted_sse):
    stream, connections = scripted_sse
    checks = Queue()
    release_old_check = threading.Event()
    first_started = threading.Event()

    def route(method, path, _headers, _body):
        assert (method, path) == ("GET", "/v1/threads")
        is_old = not first_started.is_set()
        first_started.set()
        checks.put(is_old)
        if is_old:
            assert release_old_check.wait(timeout=12)
        return 200, [{"unread_count": 1}], None

    with hub_server(route, stream=stream) as url, joined_shim(url, BUS_PUSH="claude") as shim:
        events = connections.get(timeout=5)
        try:
            events.put(("hello", {}))
            assert checks.get(timeout=7) is True
            events.put(("delivery", {"identity": "developer", "unread": 0, "leased": 0}))
            events.put(("inbox", {"from": "next-peer"}))
            assert checks.get(timeout=7) is False
            process.wait_for(lambda: len(notices(shim)) == 1, timeout=5)
            assert notices(shim)[0]["params"]["content"] == (
                "agentbus: 1 unread message, latest from next-peer"
            )
        finally:
            release_old_check.set()
            events.put(None)
