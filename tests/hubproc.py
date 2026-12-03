"""Run the real `agentbus-hub` entry point in a subprocess."""

import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx

HUB = Path(sys.executable).parent / "agentbus-hub"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def hub_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "ADMIN_TOKEN"}
    env.update(
        BUS_DB_PATH=str(tmp_path / "hub.sqlite"),
        BUS_BLOB_DIR=str(tmp_path / "blobs"),
        BUS_ARCHIVE_DIR=str(tmp_path / "archive"),
    )
    env.update(extra)
    return env


@dataclass
class RunningHub:
    url: str
    proc: subprocess.Popen
    stdout: str = ""
    stderr: str = ""


@contextmanager
def running_hub(tmp_path: Path, port: int | None = None, **env: str) -> Iterator[RunningHub]:
    """A real hub on `port` (default: a free one) with its data in `tmp_path`. Pass the same
    port and tmp_path again to restart "the same" hub."""
    port = port or free_port()
    proc = subprocess.Popen(
        [HUB],
        env=hub_env(tmp_path, ADMIN_TOKEN="t", BUS_PORT=str(port), **env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    hub = RunningHub(url=f"http://127.0.0.1:{port}", proc=proc)
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                httpx.get(f"{hub.url}/v1/health", timeout=1)
                break
            except httpx.TransportError:
                if proc.poll() is not None:
                    raise RuntimeError(f"hub exited: {proc.stderr.read()}") from None
                if time.monotonic() > deadline:
                    raise RuntimeError("hub did not start") from None
                time.sleep(0.1)
        yield hub
    finally:
        proc.terminate()
        hub.stdout, hub.stderr = proc.communicate(timeout=10)
