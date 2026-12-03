"""Runs the real `agentbus-hub` entry point in a subprocess."""

import json
import subprocess
from pathlib import Path

import httpx

from tests.hubproc import HUB, hub_env, running_hub


def test_refuses_to_start_without_admin_token(tmp_path: Path):
    p = subprocess.run([HUB], env=hub_env(tmp_path), capture_output=True, text=True, timeout=30)
    assert p.returncode == 2
    assert "ADMIN_TOKEN" in p.stderr
    assert p.stdout == ""


def test_serves_health_and_logs_json_to_stderr_only(tmp_path: Path):
    with running_hub(tmp_path) as hub:
        r = httpx.get(f"{hub.url}/v1/health", timeout=5)
        assert r.json()["ok"] is True
        assert (tmp_path / "hub.sqlite").exists()
    assert hub.stdout == ""
    lines = [json.loads(line) for line in hub.stderr.splitlines() if line.strip()]
    assert any(rec["msg"] == "hub started" for rec in lines)


def test_shutdown_does_not_hang_on_open_streams(tmp_path: Path):
    """A browser tab with the UI open holds a live stream; stopping the hub must not wait on it."""
    import threading
    import time

    with running_hub(tmp_path) as hub:
        opened = threading.Event()

        def hold_stream():
            try:
                with httpx.stream(
                    "GET", f"{hub.url}/v1/admin/stream", headers={"Authorization": "Bearer t"},
                    timeout=30,
                ) as r:  # fmt: skip
                    opened.set()
                    for _ in r.iter_lines():
                        pass
            except httpx.HTTPError:
                pass

        threading.Thread(target=hold_stream, daemon=True).start()
        assert opened.wait(5)
        t0 = time.monotonic()
    # running_hub's exit terminated the hub and waited for it (10 s limit)
    assert time.monotonic() - t0 < 6
    assert "Task was destroyed" not in hub.stderr  # leaked stream tasks at shutdown
