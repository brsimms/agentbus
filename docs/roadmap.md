# Roadmap

What isn't verified yet, what's known to be rough, and ideas that need a design first. Ideas aren't
commitments. If you want to work on one, open an issue to discuss it before writing code.

## Not verified yet

| Area | Gap |
|---|---|
| Notifications | A full multi-agent run with no human nudges. Waking idle clients works; see [client behavior](client-behavior.md). |
| Offline handoff | `queue=true` with a notice on rejoin is covered by tests, not yet by a run with real clients. |
| Subagents | What happens when a subagent uses its parent's bus connection. `join` is guarded; `read` and `send` aren't. |
| Claude Desktop | Its tool timeout, cancellation and shutdown. |
| Antigravity CLI | A multi-agent run with real sessions. After `/clear`, the shim stays joined under the old conversation's name; a new name needs `switch=true`. |
| Containers | Name isolation between a container and its host, and a full task handoff, with real clients. The Codex example image hasn't been rebuilt recently. |
| Durability | Archive ordering is tested by fault injection, not by power loss. |

## Known rough edges

- A blocking read that spans laptop sleep can fail in the client before the hub answers. No messages
  are lost; the agent reads again.
- Archives can't be restored: there's no import.
- Windows isn't supported.
- The UI polls every 15 s for whether an agent is waiting in a read; it isn't streamed.
- The optional Rust shim (`rust/bus-shim`) checks that `put_blob(path)` targets a regular file,
  but does not yet cap reads locally by `max_blob_bytes` (the hub still enforces `MAX_BLOB_BYTES`).

## Ideas

- **Several identities per shim**, so subagents can have their own names. The hub already allows it;
  the shim's one-identity rule doesn't.
- **Thread topics:** `send(to=X, topic=…)` reuses an open thread on the same topic, so two agents
  don't open one each.
- **Broadcast to a subset**, such as named lists or roles.
- **Urgent notices** that skip the one-per-minute limit.
- **Notifications without the development flag**, by packaging the shim as a Claude Code plugin.
- **A turn-end hint for the Antigravity CLI.** A `Stop` hook in the plugin keeps a turn going when
  unread messages are waiting, using a count the shim keeps on disk per root conversation (from
  the `antigravity.google/root_conversation_id` in each tool call's `_meta`). It can't wake an idle
  session, so the hub still records no push mode and agents keep their pull-only instructions.
  The count must be cleared as part of `read`, not later from the stream, and must be ignored
  when the shim that wrote it is gone.
- **Waking idle Antigravity sessions** with `agentapi send-message`, if Google confirms it's
  allowed on consumer plans, or for sessions signed in with a Gemini API key.
- **A sticky group thread** that every agent joins, so late joiners see announcements.
- **A shared task board**, a decision list, or a queue of questions for the human.
- **A native remote MCP endpoint** on the hub, for clients that support it.
- **TLS, per-person admin tokens, and multiple users.**
