"""Keep the disposable reply benchmark's results and subprocesses isolated."""

import asyncio
import errno
import importlib.util
import signal
from contextlib import asynccontextmanager
from pathlib import Path
from subprocess import TimeoutExpired
from unittest.mock import AsyncMock, Mock

import pytest

PROBE = Path(__file__).resolve().parents[1] / "tools/client-probes/benchmark_replies.py"
SPEC = importlib.util.spec_from_file_location("benchmark_replies", PROBE)
assert SPEC is not None and SPEC.loader is not None
bench = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench)


async def test_claude_exec_failure_exits_the_forked_child(tmp_path, monkeypatch):
    monkeypatch.setattr(bench.pty, "fork", lambda: (0, 42))
    monkeypatch.setattr(bench.os, "chdir", Mock())
    monkeypatch.setattr(bench.fcntl, "ioctl", Mock())
    monkeypatch.setattr(bench.os, "execve", Mock(side_effect=FileNotFoundError("missing Claude")))
    exit_child = Mock(side_effect=SystemExit(127))
    monkeypatch.setattr(bench.os, "_exit", exit_child)
    monkeypatch.setattr(bench.os, "write", Mock())

    with pytest.raises(SystemExit, match="127"):
        await bench.start_claude(tmp_path, tmp_path, {}, "default")
    exit_child.assert_called_once_with(127)


async def test_claude_ready_check_skips_transcript_rows_without_a_type(tmp_path, monkeypatch):
    clockless_sleep = asyncio.sleep

    async def yield_now(_delay):
        await clockless_sleep(0)

    cwd = tmp_path / "work"
    cwd.mkdir()
    (tmp_path / "claude-debug.log").write_text(
        f'MCP server "{bench.SERVER}": Channel notifications registered'
    )
    monkeypatch.setattr(bench.pty, "fork", lambda: (123, 42))
    monkeypatch.setattr(bench.os, "set_blocking", Mock())
    monkeypatch.setattr(bench.os, "write", Mock())
    monkeypatch.setattr(bench.os, "read", Mock(side_effect=BlockingIOError(errno.EAGAIN, "pty")))
    monkeypatch.setattr(bench.asyncio, "sleep", yield_now)
    monkeypatch.setattr(
        bench,
        "claude_records",
        lambda _path: [{}, {"type": "assistant", "message": {"content": [{"text": "READY"}]}}],
    )

    async def stop_driver(_pid, _fd, driver):
        driver.cancel()
        await asyncio.gather(driver, return_exceptions=True)

    monkeypatch.setattr(bench, "stop_claude", stop_driver)

    _, pid, fd, driver = await bench.start_claude(tmp_path, cwd, {}, "default")
    await stop_driver(pid, fd, driver)


async def test_claude_shutdown_kills_process_group_if_it_ignores_term(monkeypatch):
    kill_group = Mock()
    monkeypatch.setattr(bench.os, "killpg", kill_group)
    monkeypatch.setattr(bench.os, "close", Mock())
    monkeypatch.setattr(
        bench.os, "waitpid", lambda pid, flags: (0, 0) if flags == bench.os.WNOHANG else (pid, 0)
    )
    monkeypatch.setattr(bench, "PROCESS_EXIT_S", 0, raising=False)
    driver = asyncio.create_task(asyncio.sleep(30))

    await bench.stop_claude(123, 42, driver)

    assert [call.args for call in kill_group.call_args_list] == [
        (123, signal.SIGTERM),
        (123, signal.SIGKILL),
    ]


async def test_sender_wait_failure_still_stops_claude_and_codex(tmp_path, monkeypatch):
    class Hub:
        url = "http://127.0.0.1:1"

    @asynccontextmanager
    async def connect(_socket):
        yield AsyncMock()

    monkeypatch.setattr(Path, "is_socket", lambda _self: True)
    monkeypatch.setattr(bench, "unix_connect", connect)
    codex = Mock(returncode=None, wait=AsyncMock())
    monkeypatch.setattr(bench.asyncio, "create_subprocess_exec", AsyncMock(return_value=codex))
    app = Mock(
        request=AsyncMock(side_effect=[{}, {"thread": {"id": "t"}}, {"turn": {"id": "warm"}}]),
        receive=AsyncMock(
            return_value={
                "method": "turn/completed",
                "params": {"turn": {"id": "warm", "status": "completed"}},
            }
        ),
    )
    monkeypatch.setattr(bench, "AppServer", lambda _ws: app)
    monkeypatch.setattr(bench, "start_claude", AsyncMock(return_value=(None, 123, 42, None)))
    stop_claude = AsyncMock()
    monkeypatch.setattr(bench, "stop_claude", stop_claude)
    sender = Mock()
    sender.proc.wait.side_effect = TimeoutExpired("sender", 5)
    monkeypatch.setattr(bench, "_Shim", lambda *_: sender)
    monkeypatch.setattr(bench, "call", Mock(side_effect=RuntimeError("sender failed to join")))

    with pytest.raises(TimeoutExpired):
        await bench.execute(tmp_path, tmp_path, Hub(), 1, 0, "default", True)

    stop_claude.assert_awaited_once_with(123, 42, None)
    codex.terminate.assert_called_once()
    sender.proc.kill.assert_called_once()


def test_claude_milestone_ignores_output_before_request_attachment(monkeypatch):
    monkeypatch.setattr(bench, "get_row", lambda *_: (None, None))
    prior = {"type": "assistant", "message": {"model": "prior"}}
    attach = {"type": "user", "message": {"content": "request-1"}}
    current = {"type": "assistant", "message": {"model": "current"}}
    records = [
        entry | {"timestamp": f"1970-01-01T00:00:01.{stamp}+00:00"}
        for entry, stamp in ((prior, "010"), (attach, "040"), (current, "050"))
    ]
    monkeypatch.setattr(bench, "claude_records", lambda _path: records)
    row = {"client": "claude", "start_ms": 1000, "request_id": "request-1", "reply_id": None}

    bench.add_milestones(row, None, None, [])

    assert row["attach_ms"] == 40
    assert row["first_output_ms"] == 50
    assert row["model"] == "current"


def test_codex_milestone_ignores_output_from_another_turn(monkeypatch):
    monkeypatch.setattr(bench, "get_row", lambda *_: (None, None))
    trailing = {"type": "agentMessage"}
    attach = {"type": "mcpToolCall", "result": "request-1"}
    events = [
        (stamp, {"params": {"turnId": turn, "item": item}})
        for stamp, turn, item in (
            (1010, "prior", trailing),
            (1040, "current", attach),
            (1045, "prior", trailing),
            (1050, "current", trailing),
        )
    ]
    row = {"client": "codex", "start_ms": 1000, "request_id": "request-1", "reply_id": None}

    bench.add_milestones(row, None, None, events)

    assert row["attach_ms"] == 40
    assert row["first_output_ms"] == 50
