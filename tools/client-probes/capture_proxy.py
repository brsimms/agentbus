"""Capture the MCP frames a real client exchanges with the bus shim.

Configure a client to launch this script as its `bus` server; it starts the real `bus-shim`
(CAPTURE_SHIM, default: the venv's), forwards stdin/stdout both ways unchanged, and appends every
frame to CAPTURE_LOG as {"dir": "client" | "server", "msg": ...}. `tests/shim/fixtures/` are
built from such captures by `tools/client-probes/make_fixtures.py` (redacted).
"""

import contextlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

LOG = Path(os.environ["CAPTURE_LOG"])
SHIM = os.environ.get("CAPTURE_SHIM", str(Path(sys.executable).parent / "bus-shim"))
lock = threading.Lock()


def record(direction: str, line: bytes) -> None:
    try:
        msg = json.loads(line)
    except ValueError:
        return
    with lock, LOG.open("a") as f:
        f.write(json.dumps({"dir": direction, "msg": msg}) + "\n")


def pump(src, dst, direction: str) -> None:
    for line in iter(src.readline, b""):
        record(direction, line)
        dst.write(line)
        dst.flush()
    with contextlib.suppress(OSError):
        dst.close()


def main() -> None:
    child = subprocess.Popen([SHIM], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    t_in = threading.Thread(
        target=pump, args=(sys.stdin.buffer, child.stdin, "client"), daemon=True
    )
    t_out = threading.Thread(
        target=pump, args=(child.stdout, sys.stdout.buffer, "server"), daemon=True
    )
    t_in.start()
    t_out.start()
    t_out.join()
    sys.exit(child.wait())


if __name__ == "__main__":
    main()
