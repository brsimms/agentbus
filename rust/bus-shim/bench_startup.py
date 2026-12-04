"""Compare fresh Python and Rust shim processes with the same offline hub setting."""

import argparse
import json
import math
import os
import select
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BINARY = Path(__file__).parent / "target" / "release" / "bus-shim-rust"
ENV = {
    **{k: v for k, v in os.environ.items() if not k.startswith("BUS_")},
    "BUS_SECRET": "local-startup-benchmark-secret-1234",
    "BUS_URL": "http://127.0.0.1:1",
    "BUS_PUSH": "off",
}
INITIALIZE = json.loads((ROOT / "tests/shim/fixtures/codex.json").read_text())["frames"][0]


def sample(path):
    start = time.perf_counter_ns()
    with subprocess.Popen(
        [path],
        env=ENV,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        try:
            proc.stdin.write(json.dumps(INITIALIZE).encode() + b"\n")
            proc.stdin.flush()
            assert select.select([proc.stdout], [], [], 5)[0], f"initialize timed out for {path}"
            response = json.loads(proc.stdout.readline())
            elapsed_ms = (time.perf_counter_ns() - start) / 1e6
            assert response["id"] == INITIALIZE["id"]
            assert response["result"]["serverInfo"]["name"] == "agentbus"
            assert response["result"]["protocolVersion"] == INITIALIZE["params"]["protocolVersion"]
            proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            proc.stdin.close()

            # Use each child's own high-water RSS rather than the benchmark process's memory.
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                pid, status, usage = os.wait4(proc.pid, os.WNOHANG)
                if pid:
                    proc.returncode = os.waitstatus_to_exitcode(status)
                    assert proc.returncode == 0, (path, proc.returncode)
                    rss_bytes = usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024)
                    return elapsed_ms, rss_bytes / 2**20
                time.sleep(0.005)
            raise TimeoutError(f"shim did not exit: {path}")
        finally:
            if proc.returncode is None:
                proc.kill()
                proc.wait(timeout=5)


def summarize(samples):
    times, rss = zip(*samples, strict=True)
    return {
        "initialize_ms_p50": round(statistics.median(times), 3),
        "initialize_ms_p95": round(sorted(times)[math.ceil(0.95 * len(times)) - 1], 3),
        "peak_rss_mib_p50": round(statistics.median(rss), 3),
        "peak_rss_mib_max": round(max(rss), 3),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument(
        "--python-shim", type=Path, default=Path(sys.executable).parent / "bus-shim"
    )
    parser.add_argument("--rust-shim", type=Path, default=BINARY)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    baselines, candidates = [], []
    for i in range(args.samples):
        pair = [(baselines, args.python_shim), (candidates, args.rust_shim)]
        for samples, path in pair if i % 2 == 0 else reversed(pair):
            samples.append(sample(path))
    python, rust = summarize(baselines), summarize(candidates)
    print(
        json.dumps(
            {
                "samples_per_binary": args.samples,
                "python": python,
                "rust": rust,
                "startup_gate": all(
                    rust[key] <= python[key] / 2
                    for key in ("initialize_ms_p50", "peak_rss_mib_p50")
                ),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
