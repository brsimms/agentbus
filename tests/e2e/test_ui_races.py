"""Review UI race regressions, driven in a real browser
with responses held and released out of order via Playwright request interception."""

import json
from pathlib import Path

import httpx
import pytest

from agentbus.proof import compute_proof
from tests.hubproc import running_hub

ADMIN = {"Authorization": "Bearer t"}


class Bus:
    def __init__(self, url: str) -> None:
        self.http = httpx.Client(base_url=url)

    def join(self, group: str, name: str) -> dict:
        secret = f"secret-{group}-{name}-0123456789abcdefghijklmnop"
        proof = compute_proof(secret, group, name)
        r = self.http.post("/v1/join", json={"group": group, "name": name, "proof": proof})
        return {"Authorization": "Bearer " + r.json()["session_token"]}

    def send(self, who: dict, body: str, **kw) -> dict:
        return self.http.post("/v1/messages", json={"body": body, **kw}, headers=who).json()


def open_ui(browser, url: str, fragment: str = ""):
    page = browser.new_page()
    problems: list[str] = []
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.goto(f"{url}/ui/#{fragment}")
    page.fill("#token-input", "t")
    page.click("#login-form button")
    page.wait_for_selector("#app:not([hidden])")
    return page, problems


def test_stale_group_response_cannot_retarget_admin_actions(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        bus = Bus(hub.url)
        alice_a = bus.join("alpha", "alice")
        bus.join("alpha", "carol")
        bus.join("beta", "alice")
        bus.join("beta", "bob")
        del alice_a
        held: list = []
        page, problems = open_ui(browser, hub.url, "beta")
        page.wait_for_selector(".agent-name:has-text('bob')")

        def hold_alpha(route):  # hold alpha's agents response until we say so
            held.append(route)

        page.route("**/v1/admin/agents?group=alpha*", hold_alpha)
        page.select_option("#group-select", "alpha")
        page.wait_for_function("() => true")
        page.wait_for_timeout(300)  # alpha's agents request is now pending
        assert held, "alpha agents request was not intercepted"
        page.select_option("#group-select", "beta")
        page.wait_for_selector(".agent-name:has-text('bob')")
        for route in held:
            route.continue_()  # the stale alpha response lands now
        page.unroute("**/v1/admin/agents?group=alpha*")
        page.wait_for_timeout(500)
        names = page.locator(".agent-name .sender").all_inner_texts()
        assert sorted(names) == ["alice", "bob"], names  # beta's agents, not alpha's carol

        # The actions moved to Manage, whose rows carry their own group: the alpha and
        # beta alices are two rows, and each targets its own.
        assert page.locator(".agents-pane button:has-text('Retire')").count() == 0
        page.click("#tab-manage")
        row = page.locator('#m-agent-table tr[data-group="beta"][data-agent="alice"]')
        row.locator("button[data-action=retire]").click()
        with page.expect_request("**/retire") as req:
            page.click("#m-agent-confirm")
        assert "/v1/admin/identities/beta/alice/retire" in req.value.url
        assert problems == []


def test_reversed_thread_loads_keep_the_latest_selection(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        bus = Bus(hub.url)
        a, b = bus.join("default", "a"), bus.join("default", "b")
        tx = bus.send(a, "thread X body", to="b")["thread"]
        ty = bus.send(b, "thread Y body", to="a")["thread"]
        page, _ = open_ui(browser, hub.url)
        page.wait_for_selector(f'li[data-thread="{tx}"]')
        held: list = []
        page.route(f"**/v1/admin/threads/{tx}/view*", lambda route: held.append(route))
        page.click(f'li[data-thread="{tx}"]')
        page.wait_for_timeout(200)
        page.click(f'li[data-thread="{ty}"]')
        page.wait_for_selector("text=thread Y body")
        for route in held:
            route.continue_()
        page.unroute(f"**/v1/admin/threads/{tx}/view*")
        page.wait_for_timeout(500)
        assert "thread Y body" in page.inner_text("#messages")
        assert "thread X body" not in page.inner_text("#messages")


def test_long_thread_opens_a_page_and_search_jumps_to_an_older_message(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        bus = Bus(hub.url)
        a, b = bus.join("default", "a"), bus.join("default", "b")
        first = bus.send(a, "uniquelysearchable", to="b")
        thread = first["thread"]
        for i in range(1, 130):
            bus.send(a, f"body {i}", thread=thread)

        page, problems = open_ui(browser, hub.url)
        exports = []
        page.on("request", lambda r: exports.append(r.url) if "/export/thread/" in r.url else None)
        page.click(f'li[data-thread="{thread}"]')
        page.wait_for_selector(".msg:has-text('body 129')")
        assert page.locator(".msg").count() == 100
        page.wait_for_selector("#live.on")
        page.evaluate("""() => {
          const append = appendMessage;
          window.releaseMessage = {};
          appendMessage = (m) => {
            if (m.body.startsWith("delayed")) window.releaseMessage[m.body] = () => append(m);
            else append(m);
          };
        }""")
        bus.send(b, "delayed frame", thread=thread)
        bus.send(b, "arrived first", thread=thread)
        bus.send(b, "delayed at the tail", thread=thread)
        page.wait_for_selector(".msg:has-text('arrived first')")
        page.eval_on_selector("#messages", "(box) => { box.scrollTop = 0; }")
        anchor = page.locator(".msg").first
        anchor_id = anchor.get_attribute("data-msg")
        anchor = page.locator(f'.msg[data-msg="{anchor_id}"]')
        y = anchor.bounding_box()["y"]
        page.click("#older-messages")
        page.wait_for_selector(".msg:has-text('uniquelysearchable')", state="attached")
        assert page.locator(".msg").count() == 131
        assert abs(anchor.bounding_box()["y"] - y) < 2
        # The pagination snapshot counts both messages, but only covers the older page.
        page.evaluate("() => Object.values(window.releaseMessage).forEach((release) => release())")
        page.wait_for_selector(".msg:has-text('delayed at the tail')", state="attached")
        assert page.locator(".msg .body").all_inner_texts()[-3:] == [
            "delayed frame",
            "arrived first",
            "delayed at the tail",
        ]

        page.fill("#search-input", "uniquelysearchable")
        page.press("#search-input", "Enter")
        page.click("#search-results li:has-text('uniquelysearchable')")
        page.wait_for_selector('.msg.flash:has-text("uniquelysearchable")')
        assert page.locator(".msg").count() == 100
        assert not page.locator(".msg:has-text('body 129')").count()

        # A live append must not skip the 30 unseen messages after this historical page.
        bus.send(b, "new at the tail", thread=thread)
        page.wait_for_function("(id) => state.threads.get(id).message_count === 134", arg=thread)
        assert not page.locator(".msg:has-text('new at the tail')").count()
        page.click("#newer-messages")
        page.wait_for_selector(".msg:has-text('new at the tail')", state="attached")
        assert page.locator(".msg").count() == 134

        blob = bus.http.post(
            "/v1/blobs",
            content=b"preview contents",
            headers=b | {"Content-Type": "text/plain"},
        ).json()["blob_id"]
        bus.send(b, "live attachment", thread=thread, refs=[blob])
        attachment = page.locator(".msg:has-text('live attachment')")
        attachment.get_by_role("button", name="Show").click()
        attachment.get_by_text("preview contents").wait_for()
        assert exports == []
        assert problems == []
        page.close()


@pytest.mark.parametrize("gap_size", [1, 115])
def test_overflow_reconnects_and_resyncs(browser, tmp_path: Path, gap_size: int):
    with running_hub(tmp_path) as hub:
        bus = Bus(hub.url)
        a, b = bus.join("default", "a"), bus.join("default", "b")
        t = bus.send(a, "first", to="b")["thread"]
        page = browser.new_page()
        calls: list = []

        def stream(route):
            calls.append(route)
            if len(calls) == 1:  # a stream that immediately reports overflow
                route.fulfill(
                    status=200,
                    headers={"Content-Type": "text/event-stream"},
                    body="event: hello\ndata: {}\n\nevent: overflow\ndata: {}\n\n",
                )
            # later connections are held until the test releases them

        page.route("**/v1/admin/stream*", stream)
        page.goto(f"{hub.url}/ui/#default/{t}")
        page.fill("#token-input", "t")
        page.click("#login-form button")
        page.wait_for_selector("text=first")
        deadline = 50
        while len(calls) < 2 and deadline:  # the UI is reconnecting after the overflow
            page.wait_for_timeout(100)
            deadline -= 1
        assert len(calls) >= 2
        # committed before the new stream subscribes: only a resync on its hello can show it
        missed = [f"missed message {i:03}" for i in range(gap_size)]
        for body in missed:
            bus.send(b, body, thread=t)
        for route in calls[1:]:
            route.continue_()
        page.unroute("**/v1/admin/stream*")
        page.wait_for_selector("#live.on")
        bodies = page.locator("#messages .msg .body")
        assert bodies.all_text_contents() == ["first", *missed[:100]]
        assert page.locator("#newer-messages").is_visible() == (gap_size > 100)
        assert page.locator("#latest-messages").is_visible() == (gap_size > 100)

        # A frame received after reconnect cannot leap over the portion of the gap still unloaded.
        live = bus.send(a, "live after reconnect", thread=t)
        page.wait_for_function(
            "(args) => state.threads.get(args.thread)?.message_count === args.count",
            arg={"thread": t, "count": gap_size + 2},
        )
        if gap_size > 100:
            assert page.locator(f'[data-msg="{live["message_id"]}"]').count() == 0
            page.click("#newer-messages")
        page.locator(f'[data-msg="{live["message_id"]}"]').wait_for(state="attached")
        assert bodies.all_text_contents() == ["first", *missed, "live after reconnect"]
        assert page.locator("#newer-messages").is_hidden()
        assert page.locator("#latest-messages").is_hidden()
        page.close()


@pytest.mark.parametrize("action", ["switch", "archive"])
def test_older_page_cannot_restore_a_thread_after_navigation_or_removal(browser, tmp_path, action):
    with running_hub(tmp_path) as hub:
        bus = Bus(hub.url)
        a, b = bus.join("default", "a"), bus.join("default", "b")
        thread = bus.send(a, "original earliest message", to="b")["thread"]
        for i in range(100):
            bus.send(a, f"original {i}", thread=thread)
        other = bus.send(b, "a different conversation", to="a")["thread"]
        page, problems = open_ui(browser, hub.url, f"default/{thread}")
        page.wait_for_selector("#live.on")
        page.locator(".msg .body").get_by_text("original 99", exact=True).wait_for()

        held = []
        older = f"**/v1/admin/threads/{thread}/view?before=*"
        page.route(older, lambda route: held.append(route))
        with page.expect_request(older) as request:
            page.click("#older-messages")
        page.evaluate("() => { window.pendingOlder = state.threadLoad; }")
        assert len(held) == 1
        snapshot = bus.http.get(request.value.url, headers=ADMIN)
        assert snapshot.is_success, snapshot.text
        assert snapshot.json()["messages"][0]["body"] == "original earliest message"

        if action == "switch":
            page.click(f'li[data-thread="{other}"]')
            page.locator(".msg .body").get_by_text("a different conversation").wait_for()
        else:
            assert bus.http.patch(
                f"/v1/threads/{thread}",
                json={"status": "closed"},
                headers=a,
            ).is_success
            archived = bus.http.post("/v1/admin/archive", json={"threads": [thread]}, headers=ADMIN)
            assert archived.is_success, archived.text
            page.locator("#thread-view").wait_for(state="hidden")
            page.locator(f'li[data-thread="{thread}"]').wait_for(state="detached")

        held[0].fulfill(json=snapshot.json())
        page.evaluate("() => window.pendingOlder")
        if action == "switch":
            assert page.locator("#messages .msg .body").all_text_contents() == [
                "a different conversation",
            ]
            assert page.url.endswith(f"/{other}")
        else:
            assert page.locator("#thread-view").is_hidden()
            assert page.locator(f'li[data-thread="{thread}"]').count() == 0
        assert problems == []
        page.close()


def test_range_paging_preserves_totals_and_exports_complete_history(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        bus = Bus(hub.url)
        a, b = bus.join("default", "a"), bus.join("default", "b")
        blob = bus.http.post(
            "/v1/blobs",
            content=b"export attachment contents",
            headers=a | {"Content-Type": "text/plain", "X-Blob-Name": "early.txt"},
        ).json()["blob_id"]
        thread = bus.send(a, "earliest in transcript", to="b", refs=[blob])["thread"]
        for i in range(1, 140):
            bus.send(b, f"message {i:03}", thread=thread)
        history = bus.http.get(
            "/v1/admin/history",
            params={"thread": thread, "last_n": 140},
            headers=ADMIN,
        ).json()["messages"]
        since, until = history[25]["created_at"], history[129]["created_at"]
        expected = {m["id"] for m in history if since <= m["created_at"] <= until}
        first = next(m for m in history if m["id"] in expected)
        all_bodies = [m["body"] for m in history]

        page, problems = open_ui(browser, hub.url)
        page.wait_for_selector("#live.on")
        requests = []
        page.on("request", lambda r: requests.append((r.method, r.url)))
        page.evaluate(
            "(args) => gotoThreads(args)", {"thread": thread, "since": since, "until": until}
        )
        start = page.locator(".msg.range-start")
        start.wait_for()
        assert start.get_attribute("data-msg") == first["id"]
        count = f"{len(expected)} of {len(history)} messages between "
        assert page.locator("#range-count").inner_text().startswith(count)
        assert page.locator("#messages .msg").count() == 100
        assert page.locator("#messages .msg:not(.out-of-range)").count() < len(expected)
        assert "earliest in transcript" not in page.locator("#messages").inner_text()
        assert all("/export/thread/" not in url for _, url in requests)

        with page.expect_download() as json_download:
            page.click("#export-json")
        downloaded = json.loads(json_download.value.path().read_text())
        assert [m["body"] for m in downloaded["messages"]] == all_bodies
        assert downloaded["blobs"][blob]["content"] == "export attachment contents"
        assert downloaded["events"]
        with page.expect_download() as md_download:
            page.click("#export-md")
        transcript = md_download.value.path().read_text()
        assert all(f"\n{body}\n" in transcript for body in all_bodies)
        assert "export attachment contents" in transcript
        assert page.locator("#messages .msg").count() == 100

        page.click("#latest-messages")
        page.locator(".msg .body").get_by_text("message 139", exact=True).wait_for()
        assert page.locator("#messages .msg .body").all_text_contents() == all_bodies[-100:]
        assert start.count() == 0
        assert page.locator("#range-count").inner_text().startswith(count)

        page.click(f'li[data-thread="{thread}"]')
        start.wait_for()
        page.click("#newer-messages")
        page.locator(".msg .body").get_by_text("message 139", exact=True).wait_for(state="attached")
        page.click("#older-messages")
        page.locator(".msg .body").get_by_text("earliest in transcript").wait_for(state="attached")
        assert page.locator("#messages .msg .body").all_text_contents() == all_bodies
        assert page.locator("#messages .msg:not(.out-of-range)").count() == len(expected)
        assert start.get_attribute("data-msg") == first["id"]
        assert page.locator("#range-count").inner_text().startswith(count)
        assert all(method == "GET" for method, _ in requests)
        assert problems == []
        page.close()


def test_message_racing_the_thread_snapshot_is_not_lost(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        bus = Bus(hub.url)
        a, b = bus.join("default", "a"), bus.join("default", "b")
        t = bus.send(a, "before", to="b")["thread"]
        page, _ = open_ui(browser, hub.url)
        page.wait_for_selector("#live.on")
        held: list = []

        def snapshot_then_hold(route):
            held.append((route, route.fetch()))  # snapshot taken now, delivered later

        page.route(f"**/v1/admin/threads/{t}/view*", snapshot_then_hold)
        page.click(f'li[data-thread="{t}"]')
        page.wait_for_timeout(300)
        assert held
        bus.send(b, "after the snapshot", thread=t)  # arrives live while the export is held
        page.wait_for_timeout(300)
        route, response = held[0]
        route.fulfill(response=response)  # stale snapshot without the new message
        page.unroute(f"**/v1/admin/threads/{t}/view*")
        page.wait_for_selector("text=after the snapshot", timeout=5000)
        assert page.locator(".msg").count() == 2


def test_dead_connections_snapshot_cannot_overwrite_newer_one(browser, tmp_path: Path):
    """Connection 1's held snapshot lands after connection 2's newer one."""
    with running_hub(tmp_path) as hub:
        bus = Bus(hub.url)
        a, b = bus.join("default", "a"), bus.join("default", "b")
        bus.send(a, "old thread", to="b")
        page = browser.new_page()
        streams: list = []
        snapshots: list = []

        def stream(route):
            streams.append(route)
            if len(streams) == 1:
                route.fulfill(
                    status=200,
                    headers={"Content-Type": "text/event-stream"},
                    body="event: hello\ndata: {}\n\nevent: overflow\ndata: {}\n\n",
                )

        def threads(route):
            if not snapshots:
                snapshots.append((route, route.fetch()))  # connection 1's snapshot: held
            else:
                route.continue_()

        page.route("**/v1/admin/stream*", stream)
        page.route("**/v1/admin/threads?*", threads)
        page.goto(f"{hub.url}/ui/#default")
        page.fill("#token-input", "t")
        page.click("#login-form button")
        for _ in range(50):  # wait for the reconnect after the overflow
            if len(streams) >= 2:
                break
            page.wait_for_timeout(100)
        assert len(streams) >= 2 and snapshots
        t_new = bus.send(b, "new thread", to="a")["thread"]  # only connection 2 can know it
        for route in streams[1:]:
            route.continue_()
        page.wait_for_selector(f'li[data-thread="{t_new}"]', timeout=8000)
        route, response = snapshots[0]
        route.fulfill(response=response)  # the dead connection's stale snapshot lands last
        page.wait_for_timeout(500)
        assert page.locator(f'li[data-thread="{t_new}"]').count() == 1
        assert page.inner_text("#live") == "live"
        page.unroute("**/v1/admin/threads?*")
        page.unroute("**/v1/admin/stream*")
