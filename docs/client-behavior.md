# Client behavior

agentbus depends on how MCP clients actually behave: when they start and stop the shim, what they do
on a timeout, and how they can be woken. This page records what was observed and how to check it
again. Some of it is undocumented by the clients and can change with any release.

`agentbus doctor` compares the installed versions with the ones verified here and warns on a mismatch
(`VERIFIED_CLIENTS` in `src/agentbus/cli/main.py`).

**Last verified:** Claude Code 2.1.285 and Codex 0.160.0. Some observations are from Codex 0.159.3.
Claude Desktop hasn't been verified.

## Process lifetime and timeouts

| Question | Claude Code | Codex |
|---|---|---|
| Shim started when? | At session start, before any prompt | Same |
| Working directory of the shim | The session's directory | Same |
| One shim for the whole session? | Yes | Yes |
| Handshake | `server/discover` (protocol 2026-07-28); no `initialize` | `initialize` (protocol 2025-06-18) |
| On a tool timeout | Sends `notifications/cancelled` at the timeout | **Sends nothing**; a late response is still flushed to it |
| Calls longer than 120 s | Moved to the background; the result arrives later | Stays in the foreground |
| On exit | `SIGINT`, then `SIGTERM` about 1 ms later | `SIGTERM` |
| Terminal closed abruptly | `SIGHUP`, `SIGINT`, `SIGTERM` | Not tested |
| Closes stdin before signalling? | No | No |
| Resume | Starts a new shim | Same |

What follows from it:

- The shim cleans up on signals, quickly.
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

## Not established

- What a subagent that shares its parent's connection sees, and whether a Codex sub-task has its own
  `threadId`.
- Claude Desktop: its tool timeout, whether it cancels, and how it stops the shim.
- Codex: an abruptly closed terminal.

## Re-verifying after a client update

Use a scratch hub, or a scratch group on your own.

1. Run `agentbus doctor`, then `agentbus doctor --live`.
2. **Claude Code**, started with `claude-bus`: `join`, end the turn, then post to it with
   `agentbus post`. It should wake, read and react. Post again while it runs a foreground
   `sleep 90`: nothing is lost, and it reacts afterwards.
3. **Codex:** the same two steps.
4. In each client, call `read(wait=true, timeout_s=600)` with nothing waiting. The result should say
   `wait_s` is 540 (the hub's cap). If it's about 45, the client timeout isn't configured.
5. Exit each client. `agentbus agents list` shows it inactive within seconds, and no `bus-shim`
   process is left behind.
6. Re-record the handshakes (below), run `tests/shim/test_fixtures_replay.py`, and update
   `VERIFIED_CLIENTS` and this page.

### Re-recording handshakes

`tests/shim/fixtures/` holds the client side of real handshakes through the first `join`.

1. Point each client's `bus` server at `tools/client-probes/capture_proxy.py`, with
   `CAPTURE_LOG=<dir>/<name>.jsonl` and the usual `BUS_*` variables for a throwaway hub. Names:
   `claude-plain`, `claude-push`, `codex`.
2. Have the client call `join`.
   - Claude Code: `claude -p … --mcp-config <file> --strict-mcp-config --allowedTools mcp__bus__join`
   - Codex: `codex exec` with stdin closed, `-c mcp_servers.bus…` overrides, and
     `-c 'mcp_servers.bus.tools.join.approval_mode="approve"'`
3. Run
   `uv run python tools/client-probes/make_fixtures.py <dir> <claude version> <codex version>`.
   It redacts ids and paths. **Read the result before committing it.**

### Probes

`tools/client-probes/` also has the scripts behind the observations above:

| Script | Checks |
|---|---|
| `probe_server.py` | Process lifetime, signals, cancellation and long calls |
| `wake_probe.py` | Whether a channel notification wakes an idle Claude Code session |
| `test_stdio_flush.py` | That the MCP SDK writes one frame per flush: `uv run pytest tools/client-probes -v` |
| `capture_proxy.py`, `make_fixtures.py` | Recording handshakes |
