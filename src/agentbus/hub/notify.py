"""In-process wakeups for blocking inbox reads.

Each blocking read registers a `Waiter` before it computes its inbox, so a message committed
after that point always sets the waiter's event: no lost wakeups. Every reader has its own
waiter, so concurrent reads for one session all wake and then compete in the
lease transaction.

Notifications come from request threads (sync routes run in the threadpool) and are marshalled
onto the event loop with `call_soon_threadsafe`.
"""

import asyncio
import threading
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field


@dataclass(eq=False)
class Waiter:
    identity_id: str
    session_id: str
    # "read": a blocking inbox read (the agent is listening); "stream": a live stream that
    # only needs to notice its session ending.
    kind: str = "read"
    event: asyncio.Event = field(default_factory=asyncio.Event)


class Notifier:
    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._by_identity: dict[str, set[Waiter]] = defaultdict(set)
        self._by_session: dict[str, set[Waiter]] = defaultdict(set)
        # identity id -> number of blocking reads in progress; read from request threads
        self._listening: Counter[str] = Counter()
        self._listening_lock = threading.Lock()

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    # called on the event loop

    def register(self, identity_id: str, session_id: str, kind: str = "read") -> Waiter:
        w = Waiter(identity_id, session_id, kind)
        self._by_identity[identity_id].add(w)
        self._by_session[session_id].add(w)
        if kind == "read":
            with self._listening_lock:
                self._listening[identity_id] += 1
        return w

    def unregister(self, w: Waiter) -> None:
        for index, key in ((self._by_identity, w.identity_id), (self._by_session, w.session_id)):
            waiters = index.get(key)
            if waiters is not None and w in waiters:
                waiters.discard(w)
                if not waiters:
                    del index[key]
                if index is self._by_identity and w.kind == "read":
                    with self._listening_lock:
                        self._listening[w.identity_id] -= 1
                        if self._listening[w.identity_id] <= 0:
                            del self._listening[w.identity_id]

    def wake_all(self) -> None:
        """Wake every waiter (on the loop), e.g. so blocked reads can answer before shutdown."""
        for waiters in self._by_identity.values():
            for w in waiters:
                w.event.set()

    def waiter_count(self) -> int:
        return sum(len(ws) for ws in self._by_identity.values())

    # called from any thread

    def listening(self, identity_id: str) -> bool:
        """Whether the identity has a blocking read in progress right now."""
        with self._listening_lock:
            return self._listening[identity_id] > 0

    def messages_for(self, identity_ids: Iterable[str]) -> None:
        self._post(self._by_identity, list(identity_ids))

    def sessions_ended(self, session_ids: Iterable[str]) -> None:
        self._post(self._by_session, list(session_ids))

    def _post(self, index: dict[str, set[Waiter]], keys: list[str]) -> None:
        if self._loop is None or self._loop.is_closed() or not keys:
            return
        self._loop.call_soon_threadsafe(self._wake, index, keys)

    @staticmethod
    def _wake(index: dict[str, set[Waiter]], keys: list[str]) -> None:
        for key in keys:
            for w in index.get(key, ()):
                w.event.set()


# live stream fan-out (/v1/stream and /v1/admin/stream)

STREAM_QUEUE_MAX = 1000


@dataclass(eq=False)
class Subscriber:
    """One live stream. `group_id` None means every group (admin)."""

    group_id: str | None
    # Set for an agent's own stream: it also gets `inbox` events addressed to this identity.
    identity_id: str | None = None
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(STREAM_QUEUE_MAX))
    overflowed: bool = False


class Broker:
    """Publishes hub events to live-stream subscribers. Thread-safe publish, like Notifier."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subs: set[Subscriber] = set()

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self, group_id: str | None, identity_id: str | None = None) -> Subscriber:
        sub = Subscriber(group_id, identity_id)
        self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        self._subs.discard(sub)

    def subscriber_count(self) -> int:
        return len(self._subs)

    def publish(
        self, group_id: str, event: str, data: dict, identity_ids: list[str] | None = None
    ) -> None:
        """To the group's subscribers; with `identity_ids`, only to those identities' streams."""
        if self._loop is None or self._loop.is_closed():
            return
        targets = None if identity_ids is None else frozenset(identity_ids)
        self._loop.call_soon_threadsafe(self._deliver, group_id, event, data, targets)

    def _deliver(
        self, group_id: str, event: str, data: dict, targets: frozenset[str] | None = None
    ) -> None:
        for sub in list(self._subs):
            if sub.group_id not in (None, group_id) or sub.overflowed:
                continue
            if targets is not None and sub.identity_id not in targets:
                continue
            try:
                sub.queue.put_nowait((event, data))
            except asyncio.QueueFull:
                # A reader this far behind gets told to reconnect and catch up via the API.
                sub.overflowed = True
