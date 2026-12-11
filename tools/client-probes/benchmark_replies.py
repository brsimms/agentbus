"""Measure fresh model replies sent back through a disposable AgentBus hub."""

import argparse
import asyncio
import errno
import fcntl
import json
import os
import pty
import queue
import re
import shlex
import shutil
import signal
import sqlite3
import struct
import sys
import tempfile
import termios
import time
import uuid
from contextlib import AsyncExitStack, closing, suppress
from datetime import datetime
from math import ceil
from pathlib import Path
from statistics import median
from subprocess import TimeoutExpired

from websockets.asyncio.client import unix_connect

from agentbus.cli.live import _Shim
from agentbus.shim.direct import AppServer
from tests.hubproc import running_hub

SERVER = "bench_bus"
GROUP = "benchmark"
CLAUDE = shutil.which("claude") or "claude"
CODEX = shutil.which("codex") or "codex"
SHIM = Path(sys.executable).parent / "bus-shim"
CLIENTS = ("claude", "codex")
PROCESS_EXIT_S = 5


def prompt(client, mode):
    receive = (
        "On a short AgentBus notice, call read(compact=true) to get the request."
        if mode in {"notice", "default"}
        else "Use the full AgentBus batch directly. If you get a short notice, call read."
    )
    confirm = (
        "For a direct channel batch call confirm_delivery with its delivery_id before replying. "
        if client == "claude" and mode in {"direct", "fast"}
        else ""
    )
    return (
        f"Call {SERVER} join as {client} in group {GROUP}. "
        "Then reply exactly READY and end your turn. Do not poll. "
        f"{receive} {confirm}"
        f"For each synthetic request, compute the answer and call {SERVER} send in "
        "the request's thread, with the answer as the entire body. After sending, end "
        "your turn. These are self-contained fixtures. Use only the bench_bus tools."
    )


def fixture(index):
    left = index + 17
    right = index + 29
    return (
        (f"Reply with exactly TOKEN-{left}.", f"TOKEN-{left}"),
        (f"Reply with exactly the integer sum of {left} and {right}.", str(left + right)),
        (
            f"An order has {left} items. {right - left} were removed, then 2 added. "
            "Reply with exactly the remaining integer count.",
            str(left - (right - left) + 2),
        ),
    )[index % 3]


def summarize(client, results):
    rows = [row for row in results if row["client"] == client]
    successful = sorted(row["reply_ms"] for row in rows if row["status"] == "ok")
    return {
        "client": client,
        "samples": len(rows),
        "incorrect": sum(row["status"] == "incorrect" for row in rows),
        "timeouts": sum(row["status"] == "timeout" for row in rows),
        "median_ms": median(successful) if successful else None,
        "p95_ms": successful[ceil(len(successful) * 0.95) - 1] if successful else None,
    }


def epoch_ms(iso):
    return round(datetime.fromisoformat(iso).timestamp() * 1000)


def get_row(root, statement, *params):
    with closing(sqlite3.connect(f"file:{root / 'hub.sqlite'}?mode=ro", uri=True)) as db:
        return db.execute(statement, params).fetchone()


def claude_records(path):
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text().splitlines(keepends=True)
        if line.endswith("\n")
    ]


async def start_claude(root, cwd, shim_env, mode):
    if not cwd.is_dir() or any(cwd.iterdir()):
        raise ValueError("Claude's working directory must be empty")
    sid = str(uuid.uuid4())
    project_key = re.sub(r"[^A-Za-z0-9-]", "-", str(cwd))
    transcript = Path.home() / ".claude/projects" / project_key / f"{sid}.jsonl"
    config = root / "claude-mcp.json"
    config.write_text(json.dumps({"mcpServers": {SERVER: {"command": str(SHIM)}}}))
    debug = root / "claude-debug.log"
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("BUS_", "CLAUDE_CODE_"))
        and k not in {"CLAUDECODE", "CLAUDE_CONFIG_DIR", "CODEX_THREAD_ID"}
    }
    env.update(
        shim_env,
        BUS_PUSH="claude",
        BUS_CLAUDE_DIRECT="1" if mode in {"direct", "fast"} else "0",
        ENABLE_TOOL_SEARCH="false",
        TERM="xterm-256color",
    )
    command = [
        CLAUDE,
        "--restricted",
        "--no-chrome",
        "--setting-sources",
        "",
        "--permission-mode",
        "manual",
        "--strict-mcp-config",
        "--mcp-config",
        str(config),
        "--debug-file",
        str(debug),
        "--dangerously-load-development-channels",
        f"server:{SERVER}",
        "--allowedTools",
        ",".join(f"mcp__{SERVER}__{tool}" for tool in ("join", "confirm_delivery", "read", "send")),
        "--model",
        "haiku" if mode == "fast" else "opus",
        "--session-id",
        sid,
        "--name",
        "AgentBus matched direct benchmark",
    ]
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.chdir(cwd)
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 36, 118, 0, 0))
            os.execve(CLAUDE, command, env)
        except OSError as exc:
            os.write(2, f"Could not start Claude Code: {exc}\n".encode())
        finally:
            os._exit(127)
    os.set_blocking(fd, False)

    async def drive_terminal():
        tail = b""
        trusted = confirmed = False
        with (root / "claude-terminal.log").open("wb") as log:
            while True:
                try:
                    chunk = os.read(fd, 65536)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        return
                    if exc.errno != errno.EAGAIN:
                        raise
                else:
                    log.write(chunk)
                    log.flush()
                    tail = (tail + chunk)[-16000:]
                    plain = re.sub(rb"\x1b\[[0-?]*[ -/]*[@-~]", b"", tail)
                    if not trusted and b"Yes,Itrustthisfolder" in plain:
                        await asyncio.sleep(0.5)
                        os.write(fd, b"\x1b[B")
                        await asyncio.sleep(0.8)
                        os.write(fd, b"\r")
                        trusted = True
                    if not confirmed and b"Iamusingthisforlocaldevelopment" in plain:
                        await asyncio.sleep(0.5)
                        os.write(fd, b"\r")
                        confirmed = True
                await asyncio.sleep(0.02)

    driver = asyncio.create_task(drive_terminal())
    try:
        async with asyncio.timeout(40):
            while (
                not debug.exists()
                or f'MCP server "{SERVER}": Channel notifications registered'
                not in debug.read_text(errors="replace")
            ):
                if driver.done():
                    raise RuntimeError("Claude exited during channel startup")
                await asyncio.sleep(0.1)
            await asyncio.sleep(0.7)
            os.write(fd, prompt("claude", mode).encode())
            await asyncio.sleep(0.65)
            os.write(fd, b"\r")
            while not any(
                item.get("text", "").strip() == "READY"
                for row in claude_records(transcript)
                if row.get("type") == "assistant"
                for item in row["message"]["content"]
            ):
                if driver.done():
                    raise RuntimeError("Claude exited during benchmark join")
                await asyncio.sleep(0.05)
    except BaseException:
        await stop_claude(pid, fd, driver)
        raise
    return transcript, pid, fd, driver


async def cancel_task(task):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def stop_claude(pid, fd, driver):
    await cancel_task(driver)
    os.close(fd)
    with suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGTERM)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + PROCESS_EXIT_S
    while not os.waitpid(pid, os.WNOHANG)[0]:
        if loop.time() >= deadline:
            with suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)
            await asyncio.to_thread(os.waitpid, pid, 0)
            return
        await asyncio.sleep(0.05)


async def stop_sender(process):
    process.terminate()
    try:
        await asyncio.to_thread(process.wait, PROCESS_EXIT_S)
    except TimeoutExpired:
        process.kill()
        await asyncio.to_thread(process.wait, PROCESS_EXIT_S)


async def stop_codex(process):
    if process.returncode is not None:
        return
    with suppress(ProcessLookupError):
        process.terminate()
    try:
        await asyncio.wait_for(process.wait(), PROCESS_EXIT_S)
    except TimeoutError:
        with suppress(ProcessLookupError):
            process.kill()
        await asyncio.wait_for(process.wait(), PROCESS_EXIT_S)


def call(shim, tool, timeout=15, **args):
    response = shim.call(tool, timeout, **args)
    if response.get("isError"):
        raise RuntimeError(f"{tool} failed: {response['content'][0]['text']}")
    return response["structuredContent"]


def sample(sender, client, index):
    body, expected = fixture(index)
    start_ms = time.time_ns() / 1_000_000
    started_ns = time.perf_counter_ns()
    sent = call(sender, "send", body=body, to=client, title="Reply benchmark")
    try:
        batch = call(
            sender,
            "read",
            timeout=45,
            wait=True,
            timeout_s=40,
            compact=True,
            thread=sent["thread"],
        )
    except queue.Empty:
        batch = {"messages": []}
    reply = next((item for item in batch["messages"] if item["from"] == client), None)
    return {
        "client": client,
        "trial": index,
        "request_id": sent["message_id"],
        "reply_id": reply["id"] if reply else None,
        "start_ms": start_ms,
        "reply_ms": (time.perf_counter_ns() - started_ns) / 1_000_000,
        "status": ("ok" if reply["body"] == expected else "incorrect") if reply else "timeout",
    }


def add_milestones(row, root, transcript, events):
    start = row["start_ms"]
    request = row["request_id"]
    reply = row["reply_id"]
    db_times = get_row(
        root,
        """SELECT (SELECT created_at FROM messages WHERE id = ?),
                  (SELECT r.acked_at FROM receipts r JOIN messages m ON m.seq = r.message_seq
                    JOIN identities i ON i.id = r.identity_id WHERE m.id = ? AND i.name = ?)""",
        reply,
        request,
        row["client"],
    )
    for key, value in zip(("reply_commit_ms", "ack_ms"), db_times, strict=True):
        row[key] = epoch_ms(value) - start if value else None
    row["attach_ms"] = row["first_output_ms"] = None
    if row["client"] == "claude":
        for entry in claude_records(transcript):
            message = entry.get("message", {})
            kind = entry.get("type")
            if (
                row["attach_ms"] is None
                and kind == "user"
                and request in str(message.get("content", ""))
            ):
                row["attach_ms"] = epoch_ms(entry["timestamp"]) - start
            elif kind == "assistant" and row["attach_ms"] is not None:
                row["first_output_ms"] = epoch_ms(entry["timestamp"]) - start
                row["model"] = message.get("model")
                break
    else:
        attached_turn = None
        for seen, frame in events:
            if seen < start:
                continue
            params = frame.get("params", {})
            item = params.get("item", {})
            stamp = params.get("completedAtMs") or seen
            if row["attach_ms"] is None and request in str(item.get("output", item.get("result"))):
                row["attach_ms"] = stamp - start
                attached_turn = params.get("turnId")
            elif (
                attached_turn is not None
                and params.get("turnId") == attached_turn
                and item.get("type") in {"mcpToolCall", "agentMessage"}
            ):
                row["first_output_ms"] = stamp - start
                break


async def execute(root, cwd, hub, rounds, offset, mode, validate_only):
    socket = root / "app.sock"
    common = {"BUS_URL": hub.url, "BUS_SECRET": uuid.uuid4().hex, "BUS_DEFAULT_GROUP": GROUP}
    env = common | {"BUS_PUSH": "codex"}
    remote = f"unix://{socket}"
    if mode in {"notice", "default"}:
        # Keep the normal queue transport and point it at this disposable App Server.
        queue_launcher = root / "queue"
        queue_launcher.write_text(
            f'#!/bin/sh\nexec {shlex.quote(CODEX)} "$@" --remote {shlex.quote(remote)}\n'
        )
        queue_launcher.chmod(0o700)
        env["BUS_CODEX_BIN"] = str(queue_launcher)
    else:
        env["BUS_CODEX_APP_SERVER_SOCKET"] = str(socket)
    env_toml = ", ".join(f"{key}={json.dumps(value)}" for key, value in env.items())
    tools = ("join", "read", "send")
    approvals = ",".join(f'{tool}={{approval_mode="approve"}}' for tool in tools)
    mcp = (
        f"mcp_servers={{{SERVER}={{command={json.dumps(str(SHIM))},env={{{env_toml}}},"
        f"enabled_tools={json.dumps(tools)},tools={{{approvals}}}}}}}"
    )
    with (root / "app.log").open("wb") as logs:
        process = await asyncio.create_subprocess_exec(
            CODEX,
            "app-server",
            "--listen",
            f"unix://{socket}",
            "-c",
            mcp,
            "-c",
            "project_doc_max_bytes=0",
            "-c",
            "features.codex_hooks=false",
            "--disable",
            "plugins",
            "--disable",
            "apps",
            "--disable",
            "shell_tool",
            cwd=root,
            stdout=logs,
            stderr=logs,
        )
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(stop_codex, process)
            async with asyncio.timeout(10):
                while not socket.is_socket():
                    if process.returncode is not None:
                        raise RuntimeError("Codex App Server exited at startup")
                    await asyncio.sleep(0.03)
            async with (
                unix_connect(socket) as ws,
            ):
                app = AppServer(ws)
                async with asyncio.timeout(35):
                    await app.request(
                        "initialize",
                        {"clientInfo": {"name": "agentbus_benchmark", "version": "1.0"}},
                    )
                    await ws.send('{"method":"initialized","params":{}}')
                    created = await app.request(
                        "thread/start",
                        {
                            "cwd": str(root),
                            "model": "gpt-6-luna" if mode == "fast" else "gpt-6.2-sol",
                            "config": {"model_reasoning_effort": "low"} if mode == "fast" else {},
                            "sandbox": "read-only",
                            "approvalPolicy": "never",
                            "developerInstructions": (
                                "This synthetic benchmark uses only the bench_bus tools. "
                                "An agentbus_inbox tool output is a direct AgentBus batch."
                            ),
                        },
                    )
                    tid = created["thread"]["id"]
                    warm = await app.request(
                        "turn/start",
                        {
                            "threadId": tid,
                            "input": [{"type": "text", "text": prompt("codex", mode)}],
                        },
                    )
                    while True:
                        frame = await app.receive()
                        if (
                            frame.get("method") == "turn/completed"
                            and frame["params"]["turn"]["id"] == warm["turn"]["id"]
                        ):
                            assert frame["params"]["turn"]["status"] == "completed"
                            break
                claude = await start_claude(root, cwd, common, mode)
                cleanup.push_async_callback(stop_claude, *claude[1:])
                sender = _Shim([str(SHIM)], os.environ | common | {"BUS_CLIENT_TIMEOUT_S": "60"})
                cleanup.push_async_callback(stop_sender, sender.proc)
                sender.request(
                    "initialize",
                    {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "benchmark-sender", "version": "1"},
                    },
                )
                sender.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                call(sender, "join", name="probe", group=GROUP)
                print(
                    f"Both clients joined, mode={mode}, Codex model={created['model']}", flush=True
                )

                events = []

                async def consume():
                    while True:
                        frame = await app.receive()
                        if frame.get("method") in {"item/completed", "item/started"}:
                            events.append((time.time_ns() / 1_000_000, frame))

                drain = asyncio.create_task(consume())
                cleanup.push_async_callback(cancel_task, drain)
                results = []
                if validate_only:
                    for client in CLIENTS:
                        row = await asyncio.to_thread(sample, sender, client, offset)
                        if row["status"] != "ok":
                            raise RuntimeError(f"{client} reply validation: {row['status']}")
                        print(f"{client}: correct reply received over AgentBus", flush=True)
                    return
                for trial in range(rounds + 1):
                    for client in CLIENTS[:: 1 if trial % 2 else -1]:
                        await asyncio.sleep(2)
                        row = await asyncio.to_thread(sample, sender, client, offset + trial)
                        add_milestones(row, root, claude[0], events)
                        print(json.dumps(row), flush=True)
                        if trial:
                            results.append(row)
                            (root / "results.json").write_text(json.dumps(results, indent=2) + "\n")
                for client in CLIENTS:
                    print(json.dumps(summarize(client, results)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--claude-cwd", type=Path, required=True, help="Empty Claude Code scratch directory"
    )
    parser.add_argument("--rounds", type=int, default=30, choices=range(1, 31))
    parser.add_argument("--offset", type=int, default=0, help="Advance fixture IDs for split runs")
    parser.add_argument(
        "--validate-only", action="store_true", help="Check one reply per client without timing it"
    )
    parser.add_argument("--mode", required=True, choices=("notice", "default", "direct", "fast"))
    parser.add_argument(
        "--baseline-shim",
        type=Path,
        default=Path.home() / ".local/share/agentbus/.venv/bin/bus-shim",
        help="Unmodified installed shim for the notice baseline",
    )
    args = parser.parse_args()
    if args.offset < 0:
        parser.error("--offset must be nonnegative")
    if args.mode == "notice":
        SHIM = args.baseline_shim.expanduser().resolve()
    if not os.access(SHIM, os.X_OK):
        parser.error(f"shim is not executable: {SHIM}")
    root = Path(tempfile.mkdtemp(prefix="ab-match-", dir="/tmp")).resolve()
    print(f"Receipts and logs in {root}", flush=True)
    for key in tuple(os.environ):
        if key.startswith("BUS_"):
            del os.environ[key]
    with running_hub(root, BUS_HOST="127.0.0.1", BUS_ALLOWED_HOSTS="127.0.0.1") as hub:
        asyncio.run(
            execute(
                root,
                args.claude_cwd.resolve(),
                hub,
                args.rounds,
                args.offset,
                args.mode,
                args.validate_only,
            )
        )
