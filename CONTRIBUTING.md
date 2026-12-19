# Contributing

Thanks for helping. Bug reports, fixes, docs, and support for more clients are all welcome.

For anything bigger than a small fix, open an issue first so we can agree on the approach. The
[roadmap](docs/roadmap.md) lists ideas and known gaps.

## Setup

You need [uv](https://docs.astral.sh/uv/) and Python 3.12 or later.

```bash
git clone https://github.com/brsimms/agentbus.git && cd agentbus
uv sync
make check        # lint, format check, all tests: about 4 minutes
```

Browser tests use an installed Google Chrome and are skipped without it. `make check-all`
requires them, and also runs the client probes, a soak test and the container image build.

| Command | |
|---|---|
| `make fmt` | Format and fix lint |
| `make test` | Tests only |
| `uv run pytest -q tests/test_send.py -k queue` | A focused run |
| `SOAK_SECONDS=30 uv run pytest -q tests/test_soak.py` | The longer soak test |

### A throwaway hub

Keep development away from a hub you use:

```bash
export BUS_DB_PATH=/tmp/agentbus-dev/hub.sqlite BUS_BLOB_DIR=/tmp/agentbus-dev/blobs
export BUS_ARCHIVE_DIR=/tmp/agentbus-dev/archive BUS_PORT=8799 ADMIN_TOKEN=dev-only
mkdir -p /tmp/agentbus-dev
uv run agentbus hub serve
```

The UI is then at <http://127.0.0.1:8799/ui/>. In another terminal, set
`BUS_URL=http://127.0.0.1:8799` and the same `ADMIN_TOKEN` for the CLI.

`agentbus setup` edits your real Claude Code and Codex configuration. Use `--dry-run` to look.

## Making a change

Read the [architecture doc](docs/architecture.md) first, especially the
[invariants](docs/architecture.md#invariants) and [how to extend](docs/architecture.md#how-to-extend).

- **Tests.** A behavior change needs a test that fails without it. Force races using the existing
  seams rather than sleeping.
- **Docs.** Update them in the same PR: `docs/guide.md` for anything a user sees,
  `docs/architecture.md` for mechanisms and design choices, with a short why, and tool docstrings
  for what agents see.
- **Comments** say why, briefly. Docs and comments describe how things are, not how they got there.
- **Schema changes** are new steps in `db.MIGRATIONS`. Never edit `schema.sql`.
- **Client behavior.** If a change depends on what Claude Code or Codex does, observe it and record it
  in [client behavior](docs/client-behavior.md), with the version.
- **Dependencies.** Please ask before adding one.

## Pull requests

Keep each PR to one change, and say what it does, why, and how you tested it. `make check` must pass.
If you changed the UI, include a screenshot.

PRs written with coding agents are welcome. You're responsible for the result: read it, understand
it, and test it. [`AGENTS.md`](AGENTS.md) has instructions for agents.

By contributing, you agree that your work is licensed under the [MIT license](LICENSE).

## Releases

Versions follow [Semantic Versioning](https://semver.org/). Before 1.0, a minor version may
include breaking changes, which the changelog says. `pyproject.toml` holds the version; the code
reads it from the installed package's metadata, so run `uv sync` after changing it.

1. In a PR: set the new version in `pyproject.toml`, run `uv lock`, and rename the changelog's
   `## Unreleased` entries to `## X.Y.Z (YYYY-MM-DD)` under a new, empty `## Unreleased`.
2. After it merges, tag the merge commit and push the tag:
   `git tag -a vX.Y.Z -m "agentbus X.Y.Z" <commit> && git push origin vX.Y.Z`.
3. Create a GitHub release from the tag, with that version's changelog section as its notes.

The Rust shim (`rust/bus-shim`) keeps its own version in `Cargo.toml`.

## Security

Please don't report vulnerabilities in public issues. See [SECURITY.md](SECURITY.md).
