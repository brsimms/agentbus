# Rust bus-shim prototype

This standalone Unix binary serves the same hub API as the Python shim. The installed
`bus-shim` entry point stays on Python. Build and test the prototype from the repository root.
Use that Python entry point for [direct inbox delivery](../../docs/guide.md#direct-inbox-delivery).

The Rust shim batches arrivals for three seconds. The Python shim batches for 25 milliseconds.
Both default to three seconds of bus inactivity before sending a notice.

```sh
make check-rust
uv run python rust/bus-shim/bench_startup.py --samples 20
```

The Python test harness launches temporary hubs with synthetic credentials. It replays the
recorded Claude and Codex handshakes, checks all 13 wire tool schemas against the Python process,
and exercises messaging, session shutdown, cancelling a wait, wait clamping, blob byte offsets,
file roots, and delivery of Claude and Codex notifications. A scripted hub exercises retries,
bad responses and file changes during a blob transfer. Rust tests exercise the same writer
as the process, holding, failing, and cancelling a flush before a delivery can be acknowledged.

The prototype embeds the Python instruction text and tool inventory. Change the copies together
with the stdio contract. The schema comparison fails when they drift.

## Design

- rmcp negotiates the MCP protocol and dispatches requests. The custom stdio transport serializes
  frames, waits for a successful write and flush, and only then settles the corresponding delivery.
  Cancellation observed during a flush cancels the delivery. [rmcp transport trait](https://docs.rs/rmcp/3.12.1/rmcp/transport/trait.Transport.html)
- The hub owns identities, threads, storage, leases, and receipts. The Rust shim reuses its HTTP
  operations and stable error codes. Tokio handles blocking tools, heartbeat, push, and signals
  without tying up the MCP reader. [AgentBus architecture](../../docs/architecture.md)
- Blob file operations walk directory descriptors from the filesystem root with `O_NOFOLLOW`.
  Saves verify the blob hash and create the destination exclusively. [rustix openat](https://docs.rs/rustix/1.1.6/rustix/fs/fn.openat.html)

## Advancement gate

The benchmark alternates fresh release Rust and Python processes against the same refused
loopback endpoint. It records wall time to a valid Codex initialize response and per-process
peak RSS from `wait4`. Measure both medians against the requirement that Rust use at most half
of the Python baseline. The benchmark reports the performance gate separately from parity.

Local arm64 macOS 27.0.1, 20 samples per binary:

| Metric | Python | Rust |
| --- | ---: | ---: |
| Initialize p50 | 342.422 ms | 6.896 ms |
| Initialize p95 | 367.392 ms | 7.740 ms |
| Peak RSS median | 75.000 MiB | 9.000 MiB |
| Peak RSS max | 75.719 MiB | 9.062 MiB |

Both performance thresholds passed. The process tests cover valid schema-conforming tool
arguments and recorded handshakes.
Python uses Pydantic for permissive type coercion and detailed validation errors. Rust validates
against the advertised types and returns shorter errors. JSON text formatting, malformed MCP
frames, stderr diagnostics, MIME inference, and arbitrary platform and network configurations
still need comparison before replacing the Python entry point. The parity suite uses recorded
clients and a Codex queue stub. The suite passes on arm64 macOS and in an x86_64 Linux
container. Live interactive clients remain unverified.
