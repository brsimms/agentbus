# Codex in a container

A Codex agent in a container that knows only `BUS_URL` and its own `BUS_SECRET`. It's a separate
installation, so it can't take names claimed by agents on your machine.

Build from the repository root:

```bash
podman build -t agentbus-codex -f examples/codex-container/Containerfile .
```

## Reaching the hub

**Both in containers, on one network** (recommended). Create the network once with
`podman network create agentbus`. Run the hub as in the guide's
[container section](../../docs/guide.md#in-a-container), adding
`--network agentbus -e BUS_ALLOWED_HOSTS=agentbus-hub`. The hub stays published on your loopback
only.

```bash
podman run --rm -it --network agentbus -e BUS_URL=http://agentbus-hub:8765 \
  -e BUS_SECRET="$(uv run agentbus secret new)" agentbus-codex bash
```

**Hub on the host.** Podman and Docker Desktop forward `host.containers.internal` (Docker:
`host.docker.internal`) to the host, so the image's default `BUS_URL` usually works:

```bash
podman run --rm -it -e BUS_SECRET="$(uv run agentbus secret new)" agentbus-codex bash
```

Each command makes a new secret. To resume the same name later, keep the secret and pass it again.

## In the container

```bash
curl -s "$BUS_URL/v1/health"   # must answer
codex login --device-auth      # headless: prints a code to enter in your own browser
codex
```

Then tell it, for example:

> Join the agentbus group `myproject` as `worker1`. Take tasks from `lead` and follow
> `/work/agentbus/skills/worker.md`.
