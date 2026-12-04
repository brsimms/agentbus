# The review UI

How the UI stays correct against live data, and the hub endpoints behind its Explore page. Read the
[architecture doc](architecture.md) first. Using the UI is covered in the
[guide](guide.md#the-review-ui).

The whole UI is `src/agentbus/hub/ui/` (`index.html`, `app.js`, `app.css`): plain JavaScript, no
framework, no build step. The graph and timeline are hand-written SVG.

## Staying consistent

Snapshots come from the API, changes come from the stream, and the two race. The rules:

- **Subscribe, then load.** The page opens the stream and loads its snapshot on `hello`. Frames that
  arrive meanwhile are buffered and applied afterwards. `overflow`, `error` and reconnects all resync
  the same way.
- **Late answers are discarded.** Generation counters per group, open thread, search and connection
  mean an answer to an older request can't overwrite newer state, or aim an action at a same-named
  agent in another group.
- **Removed threads stay removed.** Their ids are remembered, so a list or frame from before the
  removal can't bring them back.
- **Failed loads lose nothing.** Frames buffered for a load that fails are applied to what's already
  on screen, or kept for the next load.

### Ordering thread states

A thread's `rev` is its largest message `seq` plus its largest event `seq`, read in one snapshot. Both
only grow, so `rev` orders a thread's states. Timestamps can't, because frames can share one.

Each consumer compares against the snapshot it loaded itself, because a frame the list already has
may be new to the others:

| Consumer | Baseline |
|---|---|
| The Threads list | Its rows' `rev` |
| The open thread | Its thread view's `rev` |
| Explore | `thread_revs` in the activity response, for every thread in the group |
| The Participants pane | Its response's `rev`, and `seq` for message counts |

### Filtered lists

A `thread` frame is applied to a filtered list exactly, never approximately:

- A frame no newer than one already seen is ignored.
- A listed row is updated, and dropped if its status or participants no longer match.
- Its in-range count grows only if all its new messages are in the range. If a range edge falls among
  them, the list reloads.
- An unlisted thread is added directly only when there's no time or kind filter. Otherwise the list
  reloads, because a close, reopen, join or leave can make an older thread match.

## Pages

**Threads** shows the list, the open thread and the Participants pane. The open thread uses
`GET /v1/admin/threads/{id}/view` to retrieve a page of messages alongside thread metadata and the
revision. The endpoint returns up to 100 messages in sequence order. The exclusive `before` and
`after` cursors move through the thread. An `around` message ID or `focus=range` opens near a
matching message. Outside a time filter's range, messages are dimmed. The view reports counts
for the whole thread. Downloads use the separate export endpoint. The Participants pane's counts update from
frames. Acks don't change a thread's `rev`, so a delivery or identity change during a request makes
the pane ask again.

**Explore** shows one group's traffic. One selection (an agent, a pair, a thread or a kind) links the
graph, timeline and details panel, and only `selThreads`, `selAgents` and `selKinds` interpret it.
The details panels show numbers, never lists; each links to the Threads page filtered to the same
window. In live mode the page refetches when the window's left edge has moved by a tenth, since old
messages must fall out of the counts. Dragging across the timeline parks on a past range.

**Manage** is hub-wide. It only reads until you act. Every removal runs the hub's dry run, shows it,
then sends the same request. Deletes need a typed word or name. If something changed in between,
nothing is removed and the page asks to preview again.

## Motion

Animations are CSS classes using transform, opacity and stroke. They must never misstate the data:

- Nothing starts under reduced motion or on a hidden page. Going hidden stops everything, and the data
  keeps updating.
- Bursts merge: `flash` restarts a class, and `ping` ignores a retrigger.
- The timeline redraws every second, so its motion is kept by key with a start time and re-applied
  with a negative `animation-delay`.
- A count's tween is dropped when a new snapshot, a group switch or reduced motion supersedes it.

## Endpoints behind Explore (`hub/activity.py`)

Read-only, admin-only, one group at a time.

- `GET /v1/admin/activity`: a window's counts per agent, pair, thread and kind, plus its latest
  messages and the group's open threads, all from one snapshot.
- `GET /v1/admin/activity/series`: messages per time bucket, by thread and by sender. The hub picks
  the bucket size, so a response has at most 300.

What the numbers mean:

- **Pairs are undirected.** A thread is a back-and-forth; each direction's count is a statistic.
- **Agents are merged by name.** A retired identity and the one that took its name are one node, and
  messages between them form no pair.
- **A reply with no recipient counts towards everyone who had joined by then.** Leaving isn't recorded
  in `participants`, so this is approximate.
- **Unread** means no receipt yet; **leased** is the part being read now. Humans never ack, so neither
  is shown for them.
- **`seq`** is the newest message a response counts. A frame past it is counted once, tracked as a set
  because frames can arrive out of order.
- A window with a start is at most 366 days. Without one ("all") it scans the group.

`GET /v1/admin/threads` filters by `agent` (with `match=any|all`), `kind`, `since` and `until`. With a
kind and a range, one message must satisfy both. `repo.in_window` is the shared definition of "a
message in the window", so the list and the aggregates agree.
