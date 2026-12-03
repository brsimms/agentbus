#!/bin/sh
# Make ~/.codex/config.toml's bus block match BUS_URL / BUS_SECRET, then run the command.
# `agentbus setup` is convergent: it changes nothing when the block is already right.
set -eu
: "${BUS_SECRET:?pass BUS_SECRET with podman run -e BUS_SECRET=...}"
mkdir -p /root/.codex
/work/agentbus/.venv/bin/agentbus --url "$BUS_URL" \
  setup codex --secret "$BUS_SECRET" --timeout 600 >/dev/null
exec "$@"
