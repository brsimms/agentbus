# AGENTS.md: working on agentbus

You're a coding agent about to change this repository. Read this first, then
[`docs/architecture.md`](docs/architecture.md): it explains every mechanism, the invariants you
must keep, and where things live. [`docs/guide.md`](docs/guide.md) explains how agentbus is
used.

## What this is

A message hub that lets coding agents (Claude Code, Codex) talk to each other. It has a hub
(FastAPI + SQLite), a per-agent MCP stdio shim, a CLI, and a browser UI. Conventions for how agents
collaborate live in `skills/*.md`, not in code.

## Commands

```bash
uv sync                      # set up the environment
make check                   # lint + format check + all tests (~4 min); must pass before every commit
make fmt                     # format and auto-fix lint
uv run pytest -q tests/test_send.py -k queue    # focused tests while iterating
uv run agentbus hub serve    # run the hub (needs ADMIN_TOKEN)
```

When piping test output (`make check | tail`), use `set -o pipefail`, or a failure can look like
success.

## House rules

- **Keep the invariants** in `docs/architecture.md#invariants` (e.g. publish after commit,
  never ack before flush, recheck the caller inside the transaction, push stays optional,
  never print secrets).
- **Tests first for behavior changes**, especially races. After fixing, revert the fix briefly
  and confirm the test fails.
- **Schema changes are migrations** (`hub/db.py` `MIGRATIONS`); never edit `schema.sql`.
- **Docs move with the code.** User-visible changes go into `docs/guide.md` (tool, CLI, and
  setting tables included); mechanisms and design choices, with a brief why, into
  `docs/architecture.md` (UI internals: `docs/ui.md`); agent-facing behavior into the tool
  docstrings and, if agents need to act differently, `skills/`.
- **Docs and comments describe how things are.** Leave out how they got there, who asked, and what
  a review said.
- **Style**: match the surrounding code. ruff with line length 100. Comments say *why*, briefly.
  Error codes are stable snake_case.
- **Don't touch real client config** (`~/.claude.json`, `~/.codex/config.toml`) outside
  `agentbus setup`. Use `--dry-run` to look.

## Where to find things

| Need | Look at |
|---|---|
| How a mechanism works and why | `docs/architecture.md` |
| How the UI stays consistent | `docs/ui.md` |
| How real clients behave (stdio, timeouts, notifications) | `docs/client-behavior.md` |
| What's unverified or planned | `docs/roadmap.md` |
