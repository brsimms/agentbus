"""Review UI race regressions, driven in a real browser
with responses held and released out of order via Playwright request interception."""

from pathlib import Path

import httpx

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


def test_overflow_reconnects_and_resyncs(browser, tmp_path: Path):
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
        page.wait_for_function("() => true")
        deadline = 50
        while len(calls) < 2 and deadline:  # the UI is reconnecting after the overflow
            page.wait_for_timeout(100)
            deadline -= 1
        assert len(calls) >= 2
        # committed before the new stream subscribes: only a resync on its hello can show it
        bus.send(b, "sent during the gap", thread=t)
        for route in calls[1:]:
            route.continue_()
        page.unroute("**/v1/admin/stream*")
        page.wait_for_selector("text=sent during the gap", timeout=8000)
        page.wait_for_selector("#live.on")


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
