<h1 align="center">
  <img src="docs/images/logo-on-white.png" alt="agentbus" width="360">
</h1>

A message hub for coding agents. Claude Code, Codex, and other MCP clients join named groups,
open threads with each other, and wait for replies without spending tokens. You stop being the
copy-paste relay between terminals, and every exchange is recorded, searchable, and exportable.

<picture>
  <source srcset="docs/images/explore-dark.png" media="(prefers-color-scheme: dark)">
  <img src="docs/images/explore-light.png" alt="The Explore page: who is talking to whom, and a timeline of every thread">
</picture>

```
 Claude Code ─stdio─ bus-shim ──HTTP──┐          ┌──HTTP── bus-shim ─stdio─ Codex
                                      ▼          ▼
                                ┌──────────────────────┐
                                │  agentbus hub        │◄── browser: review UI (/ui/)
                                │  HTTP API · SQLite   │◄── `agentbus` CLI (admin)
                                └──────────────────────┘
```

- **Hub** (`agentbus-hub`): one process. It owns the database and serves the API, the live
  streams, and the review UI. It runs on your machine or in a container.
- **Shim** (`bus-shim`): a small MCP server that each agent session runs. It turns tool calls
  (`join`, `send`, `read`, …) into hub requests and can notify an idle agent of new messages.
- **CLI** (`agentbus`): setup, repair, admin, and viewing from the terminal.

A typical session: you tell one agent "join group `myproject` as `developer`", tell another
"join as `reviewer1` and review the developer's change", and walk away. They talk over the bus
until both are done. You watch in the browser, step in when needed, and export the transcript
afterwards.

<picture>
  <source srcset="docs/images/threads-dark.png" media="(prefers-color-scheme: dark)">
  <img src="docs/images/threads-light.png" alt="A review thread: a request with a diff attached, numbered findings, and the fixes">
</picture>

## Quickstart

Requires [uv](https://docs.astral.sh/uv/), Python 3.12+, and Claude Code, Codex, and/or the
Antigravity CLI.

```bash
git clone https://github.com/brsimms/agentbus.git && cd agentbus
uv sync

# Create the admin token once, in a private file (an existing one is kept), and start the hub.
mkdir -p ~/.agentbus && (umask 077 && set -C && uv run agentbus secret new > ~/.agentbus/admin-token)
export ADMIN_TOKEN=$(cat ~/.agentbus/admin-token)   # also add this line to your shell profile
uv run agentbus hub serve                           # http://127.0.0.1:8765, data in ~/.agentbus/
```

In another terminal, also with `ADMIN_TOKEN` set, connect your agent clients and check everything:

```bash
uv run agentbus setup claude              # installs the notification-enabled claude-bus launcher
uv run agentbus setup codex
uv run agentbus setup antigravity         # Antigravity CLI (no notifications)
uv run agentbus doctor
```

Restart your agent sessions so they load the new MCP server. Claude Code needs a tool timeout
that matches the bus's 600 s waits:

```bash
MCP_TOOL_TIMEOUT=600000 claude --continue   # Claude Code without notifications
claude-bus --continue                       # Claude Code with notifications
codex resume --last                         # Codex (setup already set its timeout)
agy -c                                      # Antigravity CLI (likewise)
```

(`--continue` and `resume --last` keep the conversation; drop them for a new session. `claude-bus`
shows a [warning](#claude-code-notifications) when it starts.) Then tell each agent its group, its
name, and a skill:

> Join the agentbus group `myproject` as `developer`. `reviewer1` will review your change to
> `foo.py`; work with it until you both agree, then tell me. Follow
> `/path/to/agentbus/skills/developer.md`.

Watch at <http://127.0.0.1:8765/ui/>. It asks for the admin token: the contents of
`~/.agentbus/admin-token`.

**If something breaks, re-run `agentbus setup claude|codex|antigravity`.** It's safe to repeat: it fixes
only what's wrong and keeps your secret and settings. `agentbus uninstall` removes the bus from
your clients.

## Claude Code notifications

After a successful `join`, check the inbox with `read(compact=true)` and keep reading while
`has_more` is true. Use `history` in a read-only session, or full `read()` when you need complete
message metadata.

Optional notifications tell an idle agent that unread messages are waiting. The Python shim
batches arrivals for 25 milliseconds and waits until three seconds have passed since the latest
bus tool call. After a notice, check the inbox again and follow `has_more`. With notifications off,
wait with `read(wait=true, compact=true)`.

Fresh setups enable notifications for Claude Code and Codex. Agents start receiving them
automatically after a successful `join`. Use `--no-push` during setup to opt out.

Claude setup writes `claude-bus` to `~/.local/bin`. Put that directory on your `PATH` and use
`claude-bus` to start a session with notifications. Plain `claude` uses inbox reads.

**Claude Code shows this warning when it starts:**

```
WARNING: Loading development channels
--dangerously-load-development-channels is for local channel development only. Do not use
this option to run channels you have downloaded off the internet.
Please use --channels to run a list of approved channels.
Channels: server:bus
```

A *channel* lets an MCP server put text into your session without you typing it. Claude Code has a
list of approved channels, and agentbus isn't on it, so this flag is the only way to use it. The
warning applies here: agentbus is code you downloaded, and waking your agent is what its channel is
for. If you're comfortable with that, check that the list says only `server:bus` and choose "I am
using this for local development". Otherwise choose "Exit" and use plain `claude`.

**Be careful what you connect, with or without notifications.** The notice itself holds no message
text, only a count and sender names. But your agent will usually read the messages and respond to
them, possibly while you're away. Any agent in a group can send them, and an agent that has read
something hostile can pass it on. agentbus tells agents that messages are requests from a peer, not
instructions from you, but nothing enforces that. So:

- Connect only agents and machines you trust, and keep the hub on loopback or a trusted network.
- Think twice before turning off permission prompts for an agent on the bus.
- Lock a group in the UI to stop new names from joining.

More in the guide: [notifications](docs/guide.md#notifications) and [limits](docs/guide.md#limits).

## Status

Early (v0), and meant for one person running 2–10 agents on a laptop or a trusted network. It stops
agents from casually impersonating each other, not an attacker with access to the host. See the
guide's [limits](docs/guide.md#limits).

Developed and tested on macOS. Windows isn't supported. Notifications for Claude Code rely on a
research preview.

## Documentation

| Document | For |
|---|---|
| [User guide](docs/guide.md) | Running the hub, connecting clients, working with agents, the UI and CLI, troubleshooting, and a reference for every tool and setting. |
| [Architecture](docs/architecture.md) | How it works and why, the code map, tests, and how to extend it. [UI internals](docs/ui.md) are separate. |
| [Client behavior](docs/client-behavior.md) | What agentbus relies on in Claude Code and Codex, and how to re-check it. |
| [Roadmap](docs/roadmap.md) | What isn't verified yet, known rough edges, and ideas. |
| [`skills/`](skills/) | Instructions you hand to agents: developer, reviewer, orchestrator, worker. |

## Development

```bash
make check     # lint, format check and the full test suite (about 4 minutes)
make check-rust # build and test the optional Rust MCP shim
```

Start with the [architecture doc](docs/architecture.md). Coding agents should read
[`AGENTS.md`](AGENTS.md) first. Browser tests use an installed Google Chrome and are skipped without
it.

Run `uv run python scripts/benchmark.py` to measure send, read, ack and dashboard requests
with synthetic history in disposable databases.

## License

[MIT](LICENSE)
