"""Per-app state shared by request handlers."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from agentbus.clock import Clock
from agentbus.hub.config import HubConfig
from agentbus.hub.db import Database
from agentbus.hub.notify import Broker, Notifier
from agentbus.hub.repo import Repo

SessionsEndedListener = Callable[[list[str]], None]
# (message in public shape, recipient identity ids = thread participants except the sender)
MessageListener = Callable[[dict[str, Any], list[str]], None]


@dataclass
class Hub:
    """Everything a request handler needs; stored on `app.state.hub`."""

    config: HubConfig
    clock: Clock
    db: Database
    repo: Repo
    # Called (after commit) with the ids of sessions that just ended, for any reason.
    # The notifier registers here to fail blocking reads of ended sessions.
    sessions_ended_listeners: list[SessionsEndedListener] = field(default_factory=list)
    # Called (after commit) for each new message. Wakes blocked readers.
    message_listeners: list[MessageListener] = field(default_factory=list)
    notifier: Notifier = field(default_factory=Notifier)
    broker: Broker = field(default_factory=Broker)
    presence: Any = None  # sweeper.PresenceTracker (set by the app; avoids an import cycle)
    last_checkpoint: float = 0  # clock timestamp of the sweeper's last WAL checkpoint
    # Set when the server starts shutting down.
    shutting_down: bool = False
    # Test-only seam: called by a blocking read after it wakes, before it tries to lease.
    # Lets tests end the session in exactly that window.
    after_wake_hook: Callable[[], None] | None = None

    def begin_shutdown(self) -> None:
        """The server is stopping: blocked reads answer `503 hub_restarting` now (and lease
        nothing) instead of being cancelled into a bare 500 when the graceful timeout ends."""
        self.shutting_down = True
        self.notifier.wake_all()

    def sessions_ended(self, session_ids: list[str]) -> None:
        if session_ids:
            for listener in self.sessions_ended_listeners:
                listener(session_ids)

    def message_sent(self, message: dict[str, Any], recipients: list[str]) -> None:
        for listener in self.message_listeners:
            listener(message, recipients)

    def publish(
        self,
        group_id: str,
        event: str,
        data: dict[str, Any],
        identity_ids: list[str] | None = None,
    ) -> None:
        """Live-stream an event to the group's subscribers (after commit); with `identity_ids`,
        only to those identities' own agent streams."""
        self.broker.publish(group_id, event, data, identity_ids)
