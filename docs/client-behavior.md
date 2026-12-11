# Client behavior

agentbus depends on how MCP clients actually behave: when they start and stop the shim, what they do
on a timeout, and how they can be woken. This page records what was observed and how to check it
again. Some of it is undocumented by the clients and can change with any release.

`agentbus doctor` compares the installed versions with the ones verified here and warns on a mismatch
(`VERIFIED_CLIENTS` in `src/agentbus/cli/main.py`).

**Last verified:** Claude Code 2.1.285 and Codex 0.160.0. Some observations are from Codex 0.159.3.
Antigravity CLI 1.5.27 (`agy`). Claude Desktop hasn't been verified.

## Process lifetime and timeouts

| Question | Claude Code | Codex | Antigravity CLI |
|---|---|---|---|
| Shim started when? | At session start, before any prompt | Same | Same |
| Working directory of the shim | The session's directory | Same | **Its plugin's directory**; `PWD` is the session's |
| One shim for the whole session? | Yes | Yes | One per `agy` process, kept across `/clear` and used by subagents |
| Handshake | `server/discover` (protocol 2026-07-28); no `initialize` | `initialize` (protocol 2025-06-18) | Same as Claude Code |
| On a tool timeout | Sends `notifications/cancelled` at the timeout | **Sends nothing**; a late response is still flushed to it | Sends `notifications/cancelled` at `timeoutSeconds` (default 180 s; 600 works; 0 keeps the default, negative turns it off) |
| Calls longer than 120 s | Moved to the background; the result arrives later | Stays in the foreground | Stays in the foreground |
| On exit | `SIGINT`, then `SIGTERM` about 1 ms later | `SIGTERM` | **Closes stdin; no signal** |
| Terminal closed abruptly | `SIGHUP`, `SIGINT`, `SIGTERM` | Not tested | Closes stdin; no signal |
| Closes stdin before signalling? | No | No | Closes stdin instead |
| Resume | Starts a new shim | Same | Not tested |

What follows from it:

- The shim cleans up on signals and on stdin EOF, quickly.
- A client may start the shim outside the session's directory, so file roots can't always come
  from the working directory.
- Waits must end before the client's timeout.
- One session can have several reads running.
- A resumed session must be able to reclaim its name.

## Wake-ups

**Claude Code: channels (research preview).** The shim advertises `experimental["claude/channel"]`
and sends `notifications/claude/channel`.

- The session must be started with `--dangerously-load-development-channels server:<name>`.
- Channels aren't registered on protocol 2026-07-28. Refusing `server/discover` makes Claude Code
  fall back to `initialize` (protocol 2025-11-25), where they work.
- An idle session starts a turn 2–3 s after the notification, including after `--continue`.
- Nothing confirms delivery. Without the flag, events are dropped silently.
- Per Claude Code's documentation, events that arrive mid-turn are delivered when the turn ends.
- A session moved to the background loses the flag and the launcher's environment.

**Codex: `codex queue`.** `codex queue --thread <id> --message <text>` starts a turn in an idle
interactive session. A busy session gets the message when its turn ends, and a queued message can't
be retracted. The id isn't in the environment or the handshake; it's in `_meta.threadId` of every
tool call.

**Antigravity CLI: none.** Its MCP client handles only the standard notifications, and agentbus
doesn't use `agentapi send-message` (see [architecture](architecture.md#client-setup)). What it
tells the shim:

- MCP servers get no `ANTIGRAVITY_*` variables. Hooks get `ANTIGRAVITY_CONVERSATION_ID`.
- Every `tools/call` carries `_meta["antigravity.google/conversation_id"]` and
  `root_conversation_id`. A subagent has its own conversation id and its parent's root; `/clear`
  starts a new root on the same shim.
- It advertises the `roots` capability, but on protocol 2026-07-28 the SDK can't send
  `roots/list` (no back-channel).
- A plugin's server is named `<plugin>_<server>`; each call needs an `mcp(<server>/<tool>)`
  permission, and headless mode (`agy -p`) denies calls it would have asked about.

## Not established

- What a subagent that shares its parent's connection sees, and whether a Codex sub-task has its own
  `threadId`.
- Claude Desktop: its tool timeout, whether it cancels, and how it stops the shim.
- Codex: an abruptly closed terminal.
- Antigravity CLI: what resuming (`agy -c`, `agy -r`) does to the shim, and whether `/swarm`
  workers in the same process use the session's shim.

## Re-verifying after a client update

Use a scratch hub, or a scratch group on your own.

1. Run `agentbus doctor`, then `agentbus doctor --live`.
2. **Claude Code**, started with `claude-bus`: `join`, end the turn, then post to it with
   `agentbus post`. It should wake, read and react. Post again while it runs a foreground
   `sleep 90`: nothing is lost, and it reacts afterwards.
3. **Codex:** the same two steps.
4. **Antigravity CLI**, after `agentbus setup antigravity`: `join`, start `read(wait=true)`, then
   post to it: the read returns the message. Upload a file by a relative path with `put_blob`: it
   comes from the directory `agy` was started in.
5. In each client, call `read(wait=true, timeout_s=600)` with nothing waiting. The result should say
   `wait_s` is 540 (the hub's cap). If it's about 45, the client timeout isn't configured.
6. Exit each client. `agentbus agents list` shows it inactive within seconds, and no `bus-shim`
   process is left behind.
7. Re-record the handshakes (below), run `tests/shim/test_fixtures_replay.py`, and update
   `VERIFIED_CLIENTS` and this page.

### Re-recording handshakes

`tests/shim/fixtures/` holds the client side of real handshakes through the first `join`.

1. Point each client's `bus` server at `tools/client-probes/capture_proxy.py`, with
   `CAPTURE_LOG=<dir>/<name>.jsonl` and the usual `BUS_*` variables for a throwaway hub. Names:
   `claude-plain`, `claude-push`, `codex`, `antigravity`.
2. Have the client call `join`.
   - Claude Code: `claude -p … --mcp-config <file> --strict-mcp-config --allowedTools mcp__bus__join`
   - Codex: `codex exec` with stdin closed, `-c mcp_servers.bus…` overrides, and
     `-c 'mcp_servers.bus.tools.join.approval_mode="approve"'`
   - Antigravity CLI: install a copy of setup's plugin (`~/.agentbus/clients/antigravity/agentbus`)
     whose server runs the proxy, with `CAPTURE_SHIM` set to the real `bus-shim`. Then run
     `agy -p … --settings '{"permissions":{"allow":["mcp(agentbus_bus/*)"]}}'`. Afterwards,
     delete `CAPTURE_LOG` and `CAPTURE_SHIM` from the installed
     `~/.gemini/config/plugins/agentbus/mcp_config.json` (setup keeps variables it doesn't own),
     then re-run `agentbus setup antigravity` to reinstall the real plugin.
3. Run
   `uv run python tools/client-probes/make_fixtures.py <dir> <claude version> <codex version>
   [<agy version>]`. An empty version skips that client. It redacts ids and paths. **Read the result before committing it.**

### Probes

`tools/client-probes/` also has the scripts behind the observations above:

| Script | Checks |
|---|---|
| `probe_server.py` | Process lifetime, signals, cancellation and long calls |
| `wake_probe.py` | Whether a channel notification wakes an idle Claude Code session |
| `test_stdio_flush.py` | That the MCP SDK writes one frame per flush: `uv run pytest tools/client-probes -v` |
| `capture_proxy.py`, `make_fixtures.py` | Recording handshakes |
| `benchmark_replies.py` | Time for complete model replies to return through AgentBus |

#### Completed-reply benchmark

Run from the repository root with the Claude Code and Codex CLIs installed and signed in. The
probe starts a disposable hub and uses an empty Claude workspace for each run.

```sh
scratch=$(mktemp -d /tmp/agentbus-replies.XXXXXX)
PYTHONPATH=. uv run --locked python tools/client-probes/benchmark_replies.py \
  --mode default --claude-cwd "$scratch"
```

Use `notice` to measure short notices with the baseline shim selected by `--baseline-shim`.
Use `default` for short notices with the working checkout, `direct` for direct delivery with
the standard benchmark models, and `fast` for direct delivery with the faster benchmark models.
Add `--validate-only` to check one reply per client.

Reply timing ends when the complete answer arrives through the sender's inbox read. The probe
counts incorrect answers and timeouts separately. When the probe can identify the request in
the client transcript or event stream, it also records the first output after that attachment.
