"""Push wake-ups: tell an idle agent that messages are waiting.

Push is optional (`BUS_PUSH=off|claude|codex`, default off). Everything works without it; a
notice only nudges an agent whose turn has ended to `read` again. The inbox, leases and acks stay
authoritative: a notice carries no message content and is never acked.

- `InboxListener` follows the session's stream for `inbox` hints and the agent's
  own `delivery` counts. A reconnect rechecks the inbox.
- `Notifier` batches hints and checks the real unread count before sending. A successful notice
  covers the current unread batch. A drained inbox starts a new batch.
- Delivery: Claude Code gets a `notifications/claude/channel` event (only shown if the session
  was started with channels enabled); Codex gets `codex queue --thread <its session id>`.
- `ClientStdin` adapts the MCP handshake: with Claude push it refuses `server/discover`, so
  Claude Code falls back to the classic `initialize` (it doesn't register channels on protocol
  2026-07-28). With Codex push it learns the session id that Codex sends in every
  tool call's `_meta`.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from agentbus.shim.client import HubClient, HubError, HubUnavailable
from agentbus.shim.config import DEFAULT_PUSH_QUIET_S

log = logging.getLogger("agentbus.shim")

PUSH_MODES = ("off", "claude", "codex")
DEBOUNCE_S = 0.025  # let a burst of messages land before the first notice
BUSY_RETRY_S = 1.0  # a read is in progress: look again shortly
CODEX_QUEUE_TIMEOUT_S = 30.0
RECONNECT_DELAYS_S = (1, 2, 5, 10, 30)

Deliver = Callable[[str, dict[str, str]], Awaitable[bool | None]]


def notice_text(unread: int, threads: int, senders: list[str]) -> str:
    """Short and content-free: a phone notification, not an instruction."""
    msgs = f"{unread} unread message{'s' if unread != 1 else ''}"
    where = f" in {threads} threads" if threads > 1 else ""
    latest = f", latest from {', '.join(senders)}" if senders else ""
    return f"agentbus: {msgs}{where}{latest}"


class Notifier:
    def __init__(
        self,
        hub: HubClient,
        deliver: Deliver,
        *,
        interval_s: float,
        reads_in_progress: Callable[[], int],
        token: str | None = None,
        last_activity: Callable[[], float | None] = lambda: None,
        quiet_s: float = DEFAULT_PUSH_QUIET_S,
        debounce_s: float = DEBOUNCE_S,
        busy_retry_s: float = BUSY_RETRY_S,
    ) -> None:
        self.hub = hub
        # The session this notifier serves: one notifier per session, and it goes
        # quiet as soon as the shim's session changes, so nothing carries over to a new identity.
        self.token = token
        self.deliver = deliver
        self.interval_s = interval_s
        self.reads_in_progress = reads_in_progress
        self.debounce_s = debounce_s
        self.busy_retry_s = busy_retry_s
        self.last_activity = last_activity  # loop time of the agent's last bus tool call
        self.quiet_s = quiet_s
        self._senders: list[str] = []  # since the last notice, in arrival order
        self._last_sent: float | None = None
        self._timer: asyncio.Task | None = None
        # An empty-inbox event can race a check or delivery from the previous batch.
        self._batch = 0
        self._notified = False
        self._dirty = False
        self.sent: list[str] = []  # for tests and logs

    def _current(self) -> bool:
        return self.token is None or self.hub.token == self.token

    def stop(self) -> None:
        """The session is over (switch, re-join, end): drop anything pending."""
        self.token = ""  # matches no session: never current again
        if self._timer is not None:
            self._timer.cancel()

    def hint(self, event: dict[str, Any]) -> None:
        """A message for this identity was committed (an `inbox` stream event)."""
        if self._notified:
            return
        sender = event.get("from")
        if isinstance(sender, str) and sender not in self._senders:
            self._senders.append(sender)
        self._dirty = True
        self._schedule()

    def update_unread(self, unread: int, leased: int) -> None:
        """Rearm only when fully drained, and check messages that became available."""
        if unread == 0:
            self._batch += 1
            self._notified = False
            self._dirty = False
            self._senders.clear()
        elif unread > leased:
            self.hint({})

    def check(self) -> None:
        """A stream connection can have missed a drain or messages queued before join."""
        self._batch += 1
        self._notified = False
        self._senders.clear()
        self.hint({})

    def _schedule(self, delay: float | None = None) -> None:
        if self._timer is not None and not self._timer.done():
            return  # the pending notice will include this
        if delay is None:
            delay = self.debounce_s
            if self._last_sent is not None:
                loop = asyncio.get_running_loop()
                delay = max(delay, self._last_sent + self.interval_s - loop.time())
        self._timer = asyncio.create_task(self._fire_after(delay))

    async def _fire_after(self, delay: float) -> None:
        await asyncio.sleep(delay)
        try:
            await self._fire()
        except asyncio.CancelledError:
            raise
        except Exception:  # a notice is best-effort; never take the shim down
            log.exception("push: notice failed")
        finally:
            if self._timer is asyncio.current_task():
                self._timer = None
                if self._dirty:
                    # A new batch, a hint not covered by the snapshot, or a failed check.
                    self._schedule()

    async def _fire(self) -> None:
        if not self._current() or not self._dirty or self._notified:
            self._dirty = False
            return
        if self.reads_in_progress() > 0:
            # A whole-inbox read is running: it returns these messages itself. Look again
            # shortly in case it was about to time out.
            self._timer = None
            self._schedule(self.busy_retry_s)
            return
        last = self.last_activity()
        if last is not None:
            idle = asyncio.get_running_loop().time() - last
            if idle < self.quiet_s:
                # The agent is active: defer (never drop). Hints keep accumulating; once it
                # has been quiet for quiet_s, check again and notify if anything is still
                # unread.
                self._timer = None
                self._schedule(self.quiet_s - idle)
                return
        # Snapshot before querying: a hint arriving during the query may be for a
        # message the query's snapshot doesn't include, so it must leave the notifier dirty and
        # earn a (rate-limited) follow-up, even if this check finds nothing unread.
        self._dirty = False
        senders, self._senders = self._senders, []
        activity_before = self.last_activity()
        batch = self._batch
        try:
            threads = await self.hub.request("GET", "/v1/threads", params={"mine": "true"})
        except HubError as e:
            if e.status == 401:  # the session is gone; a new join brings a new notifier
                return
            if batch == self._batch:
                self._retry_later(senders, e)
            return
        except HubUnavailable as e:
            if batch == self._batch:
                self._retry_later(senders, e)
            return
        unread_threads = [t for t in threads if t.get("unread_count")]
        unread = sum(t["unread_count"] for t in unread_threads)
        if unread == 0:
            return  # already read: no notice
        if not self._current() or batch != self._batch:
            return
        if self.last_activity() != activity_before or self.reads_in_progress() > 0:
            # The agent became active (maybe reading these very messages) while we checked:
            # the snapshot may be stale. Defer again, keeping the senders for the next notice.
            self._senders = senders + [x for x in self._senders if x not in senders]
            self._dirty = True
            self._timer = None
            self._schedule(self.busy_retry_s if self.reads_in_progress() > 0 else None)
            return
        text = notice_text(unread, len(unread_threads), senders)
        if await self.deliver(text, {"unread": str(unread)}):
            # Direct delivery consumes a batch. Hints for any remaining work stay eligible.
            return
        self._last_sent = asyncio.get_running_loop().time()
        if batch == self._batch:
            self._notified = True
            self._dirty = False
            self._senders.clear()
        self.sent.append(text)
        log.info("push: notice sent", extra={"unread": unread})

    def _retry_later(self, senders: list[str], err: Exception) -> None:
        log.info("push: unread check failed; retrying later", extra={"err": str(err)})
        self._senders = senders + [s for s in self._senders if s not in senders]
        self._dirty = True
        self._timer = None
        self._schedule(self.interval_s)  # don't hammer an unreachable hub

    async def aclose(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._timer


class InboxListener:
    """Follows `/v1/stream` for one session and feeds `inbox` hints to the notifier."""

    def __init__(self, hub: HubClient, notifier: Notifier, token: str, name: str) -> None:
        self.hub = hub
        self.notifier = notifier
        self.token = token  # the session this listener belongs to; stops when it's replaced
        self.name = name
        self.connected = asyncio.Event()  # for tests

    async def run(self) -> None:
        attempt = 0
        while self.hub.token == self.token:
            try:
                async for event, data in self._events():
                    if event == "hello":
                        attempt = 0
                        self.connected.set()
                        # Messages may be waiting from before the join, or have arrived while
                        # the stream was down (the first connect counts too). A zero
                        # unread count suppresses the notice.
                        self.notifier.check()
                    elif event == "inbox":
                        self.notifier.hint(data)
                    elif event == "delivery" and data.get("identity") == self.name:
                        unread, leased = data.get("unread"), data.get("leased")
                        if isinstance(unread, int) and isinstance(leased, int):
                            self.notifier.update_unread(unread, leased)
                    elif event == "error":
                        # The hub ended the session (revoked, replaced elsewhere, expired...).
                        # The local token hasn't changed, so stop this session's notifier
                        # explicitly, including a check or delivery in flight.
                        log.info("push: stream closed by hub", extra={"err": data.get("error")})
                        self.notifier.stop()
                        return  # a new join starts a new listener and notifier
            except HubError as e:
                if e.status == 401:  # the session is gone
                    log.info("push: stream refused; session gone", extra={"err": str(e)})
                    self.notifier.stop()
                    return
                log.info("push: stream dropped", extra={"err": str(e)})
            except (httpx.HTTPError, ValueError) as e:
                log.info("push: stream dropped", extra={"err": str(e)})
            self.connected.clear()
            delay = RECONNECT_DELAYS_S[min(attempt, len(RECONNECT_DELAYS_S) - 1)]
            attempt += 1
            await asyncio.sleep(delay)

    async def _events(self):
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "text/event-stream"}
        timeout = httpx.Timeout(10, read=60)  # the hub sends a keepalive every 15 s
        async with self.hub.http.stream(
            "GET", "/v1/stream", headers=headers, timeout=timeout
        ) as resp:
            if resp.status_code >= 400:
                body = (await resp.aread()).decode(errors="replace")
                raise HubError(resp.status_code, "stream_refused", body[:200])
            event, data = "message", []
            async for line in resp.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data.append(line[5:].lstrip())
                elif line == "":
                    if data:
                        yield event, json.loads("\n".join(data))
                    event, data = "message", []


async def codex_queue(
    codex_bin: str, thread_id: str, text: str, *, remote: str | None = None
) -> None:
    """Queue a user message for a Codex session (`codex queue`)."""
    remote_args = ("--remote", remote) if remote else ()
    proc = await asyncio.create_subprocess_exec(
        codex_bin, "queue", "--thread", thread_id, "--message", text, *remote_args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )  # fmt: skip
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), CODEX_QUEUE_TIMEOUT_S)
    except BaseException as e:
        # Timed out, or cancelled because the session changed or the shim is stopping:
        # never leave a child behind that could still queue an old session's notice.
        if proc.returncode is None:
            proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.shield(proc.wait())
        if isinstance(e, TimeoutError):
            raise RuntimeError("codex queue timed out") from None
        raise
    if proc.returncode != 0:
        raise RuntimeError(f"codex queue exited {proc.returncode}: {out.decode()[-300:]}")


class ClientStdin:
    """Wraps the transport's stdin to adapt the handshake for push (see module docstring)."""

    def __init__(self, inner: Any, *, refuse_discover: bool, on_thread_id=None, reply=None):
        self.inner = inner.__aiter__()
        self.refuse_discover = refuse_discover
        # Called with (Codex session id, tool name, JSON-RPC request id) for each tool call.
        self.on_thread_id: Callable[[str, str, Any], None] | None = on_thread_id
        self.reply: Callable[[str], Awaitable[None]] | None = reply

    def __aiter__(self) -> "ClientStdin":
        return self

    async def __anext__(self) -> str:
        while True:
            line = await self.inner.__anext__()
            if self.refuse_discover and "server/discover" in line:
                msg = _parse(line)
                if msg.get("method") == "server/discover" and "id" in msg and self.reply:
                    error = {"code": -32601, "message": "Method not found"}
                    await self.reply(
                        json.dumps({"jsonrpc": "2.0", "id": msg["id"], "error": error})
                    )
                    log.info("push: refused server/discover (classic handshake for channels)")
                    continue
            if self.on_thread_id is not None and "tools/call" in line:
                params = _parse(line).get("params") or {}
                meta = params.get("_meta") or {}
                turn = meta.get("x-codex-turn-metadata") or {}
                tid = meta.get("threadId") or (
                    turn.get("thread_id") if isinstance(turn, dict) else None
                )
                if isinstance(tid, str) and tid:
                    msg_id = _parse(line).get("id")
                    self.on_thread_id(tid, str(params.get("name", "")), msg_id)
            return line


def _parse(line: str) -> dict:
    try:
        msg = json.loads(line)
    except ValueError:
        return {}
    return msg if isinstance(msg, dict) else {}
