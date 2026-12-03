"""The Explore page in a real browser against a real hub.
Assertions are on state and classes, never on animation timing."""

from pathlib import Path

import httpx
import pytest

from agentbus.proof import compute_proof
from tests.hubproc import running_hub

# Records whether any graph element ever gets the `pulse` class (timing is never asserted).
WATCH_PULSE = """() => { window.__pulsed = false;
  new MutationObserver((ms) => {
    for (const m of ms) if (m.target.classList?.contains('pulse')) window.__pulsed = true;
  }).observe(document.querySelector('#x-graph'),
             { subtree: true, attributes: true, attributeFilter: ['class'] }); }"""


def _join(http: httpx.Client, name: str, group: str = "project") -> dict:
    secret = f"s-{name}-0123456789abcdefghijklmnopqrstuvwxyz"
    r = http.post("/v1/join", json={"group": group, "name": name,
                                    "proof": compute_proof(secret, group, name)})  # fmt: skip
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["session_token"]}


def _seed(http: httpx.Client) -> dict:
    dev, rev = _join(http, "dev"), _join(http, "rev")
    t = http.post("/v1/messages", headers=dev, json={
        "body": "please review", "to": "rev", "kind": "request", "title": "Parser fix"},
    ).json()["thread"]  # fmt: skip
    http.post("/v1/messages", json={"body": "found two", "thread": t, "kind": "findings"},
              headers=rev)  # fmt: skip
    return {"dev": dev, "rev": rev, "thread": t}


def _open(page, url: str, problems: list[str]) -> None:
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.goto(url + "/")
    page.fill("#token-input", "t")
    page.click("#login-form button")
    page.wait_for_selector("#group-select option[value=project]", state="attached")
    page.select_option("#group-select", "project")
    page.click("#tab-explore")
    page.wait_for_selector('#x-graph .node[data-agent="rev"]')


def _edge_title(page, pair: str) -> str:
    return page.locator(f'#x-graph .edge[data-pair="{pair}"] title').text_content()


def test_live_snapshot_then_frames_tick_bump_and_pulse(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        # the snapshot: tiles, nodes, edges, a lane and its ticks
        assert page.inner_text("#x-total") == "2"
        assert "2 messages (dev 1, rev 1) in 1 thread" in _edge_title(page, "dev↔rev")
        assert page.locator("#x-mode").inner_text() == "Live"
        assert page.locator("#x-timeline .tick").count() == 2
        assert "Parser fix" in page.text_content("#x-timeline")
        assert "rev: 1" in page.inner_text("#x-tiles")  # rev hasn't read "please review"

        # a posted message: a new tick, the edge bumps, and it pulses
        page.evaluate(WATCH_PULSE)
        http.post("/v1/messages", json={"body": "fixed", "thread": s["thread"]}, headers=s["dev"])
        page.wait_for_function("() => document.querySelectorAll('#x-timeline .tick').length === 3")
        page.wait_for_selector("#x-total:text-is('3')")  # the count tweens to it
        assert "3 messages (dev 2, rev 1) in 1 thread" in _edge_title(page, "dev↔rev")
        width = page.get_attribute('#x-graph .edge[data-pair="dev↔rev"]', "stroke-width")
        assert float(width) == pytest.approx(1.2 + 2 * 2)  # log2(1 + 3) * 2 + 1.2
        page.wait_for_function("() => window.__pulsed === true")
        # the unread tile follows the delivery frames
        page.wait_for_function(
            "() => document.querySelector('#x-tiles').innerText.includes('rev: 2')"
        )
        assert problems == []
        page.close()


def test_brushing_parks_counts_new_messages_and_back_to_live_refetches(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        box = page.locator("#x-timeline").bounding_box()
        y = box["y"] + box["height"] / 2
        page.mouse.move(box["x"] + box["width"] * 0.3, y)
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] * 0.6, y, steps=5)
        page.mouse.up()
        page.wait_for_selector("#x-back:not([hidden])")
        assert page.locator("#x-mode").inner_text() == "Paused"
        assert "x-pill paused" in page.get_attribute("#x-mode", "class")
        before = page.inner_text("#x-total")
        http.post("/v1/messages", json={"body": "while paused", "thread": s["thread"]},
                  headers=s["dev"])  # fmt: skip
        page.wait_for_selector("#x-new:text('1 new since paused')")
        assert page.inner_text("#x-total") == before  # frames don't change a parked view
        with page.expect_request(lambda r: "/v1/admin/activity?" in r.url):
            page.click("#x-back")
        page.wait_for_selector("#x-mode:text('Live')")
        page.wait_for_function("() => document.querySelector('#x-total').textContent === '3'")
        assert page.locator("#x-new").is_hidden()
        assert problems == []
        page.close()


def test_select_a_thread_and_open_it_in_threads(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        # real clicks: a lane label selects its thread; agents mode shows its participants
        page.locator("#x-timeline .lane-label", has_text="Parser fix").first.click()
        page.wait_for_selector("#x-context h3:text('Parser fix')")
        page.click('.x-lane[data-lanes="agents"]')
        page.locator("#x-timeline .lane-label", has_text="rev").first.wait_for()
        # ... and a tick selects its message
        first_tick = page.locator("#x-timeline .tick").first
        first_id = first_tick.get_attribute("data-msg")
        tick = first_tick.bounding_box()  # a line: zero width, so click its coordinates
        page.mouse.click(tick["x"] + 0.5, tick["y"] + tick["height"] / 2)
        page.wait_for_function(f"() => ex.sel && ex.sel.msg === '{first_id}'")
        page.wait_for_selector("#x-context h3:text('Parser fix')")
        page.wait_for_selector("#x-context .x-msg >> nth=1")
        page.click("#x-open")  # opens at the clicked tick's message
        page.wait_for_selector("#tab-threads[aria-selected=true]")
        page.wait_for_selector(f'.msg.flash[data-msg="{first_id}"]')
        assert s["thread"] in page.evaluate("() => location.hash")
        assert problems == []
        page.close()


def test_reduced_motion_never_applies_the_pulse(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page(reduced_motion="reduce")
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.evaluate(WATCH_PULSE)
        http.post("/v1/messages", json={"body": "calm", "thread": s["thread"]}, headers=s["dev"])
        page.wait_for_function("() => document.querySelectorAll('#x-timeline .tick').length === 3")
        assert "3 messages" in _edge_title(page, "dev↔rev")  # the update itself still happens
        assert page.evaluate("() => window.__pulsed") is False
        assert problems == []
        page.close()


def test_waiting_agents_breathe_from_the_agents_poll(browser, tmp_path: Path):
    """Presence frames carry only `active`, so `listening` comes from the agents
    poll; the node and the tile must follow it in live mode."""
    import threading

    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        _seed(http)
        quiet = _join(http, "quiet")  # nothing to read, so its read really waits
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        node = '#x-graph .node[data-agent="quiet"]'
        assert "listening" not in page.get_attribute(node, "class")
        waiter = threading.Thread(target=lambda: httpx.get(
            f"{hub.url}/v1/inbox", params={"wait": "true", "timeout_s": 8}, headers=quiet,
            timeout=30))  # fmt: skip
        waiter.start()
        page.wait_for_timeout(500)
        page.evaluate("() => loadAgents()")  # what the 15 s poll does
        page.wait_for_selector(f"{node}.listening")
        assert "quiet (waiting)" in page.inner_text("#x-tiles")
        assert problems == []
        page.close()
        waiter.join()


# snapshots and frames


def test_frames_during_a_reload_are_neither_lost_nor_double_counted(browser, tmp_path: Path):
    """A message that arrives while the snapshot loads is replayed onto it once."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        held = []
        page.route("**/v1/admin/activity?*", lambda route: held.append(route))
        page.click('.x-win[data-win="15m"]')  # a reload, held at its activity request
        page.wait_for_function("() => ex.loading === true")
        for i in range(2):
            http.post("/v1/messages", json={"body": f"during {i}", "thread": s["thread"]},
                      headers=s["dev"])  # fmt: skip
        page.wait_for_function("() => ex.pending.length >= 2")
        for r in held:
            r.continue_()  # its snapshot was taken after the two messages: seqs dedupe them
        page.unroute("**/v1/admin/activity?*")
        page.wait_for_function("() => ex.loading === false && ex.pending.length === 0")
        page.wait_for_selector("#x-total:text-is('4')")  # a replayed frame may tween
        assert page.locator("#x-timeline .tick").count() == 4
        # the series was taken before the two messages and the activity after: each is
        # reconciled on its own
        assert page.evaluate("() => ex.series.buckets.reduce((n, b) => n + b.total, 0)") == 4
        http.post("/v1/messages", json={"body": "after", "thread": s["thread"]}, headers=s["dev"])
        page.wait_for_function("() => document.querySelector('#x-total').textContent === '5'")
        assert problems == []
        page.close()


def test_a_parked_window_drills_into_its_own_messages_only(browser, tmp_path: Path):
    """Context and Open in Threads stay inside the parked range."""
    import time

    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        time.sleep(1.1)  # so "until" can fall between the seeded and the later message
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        first = page.evaluate("() => ex.msgs.map((m) => m.id)")
        until = page.evaluate("() => new Date(Date.now() - 500).toISOString()")
        http.post("/v1/messages", json={"body": "later", "thread": s["thread"]}, headers=s["dev"])
        page.wait_for_function("() => ex.msgs.length === 3")
        later = page.evaluate("() => ex.msgs[2].id")
        page.evaluate(f"() => select({{ type: 'thread', id: '{s['thread']}', msg: '{later}' }})")
        page.evaluate(f"""() => {{ ex.mode = 'history'; ex.since = null; ex.until = '{until}';
            return loadExplore(); }}""")
        page.wait_for_selector("#x-mode:text('Paused')")  # the earlier selection stays
        page.wait_for_selector("#x-context .x-msg")
        shown = page.eval_on_selector_all("#x-context .x-msg", "els => els.map(e => e.dataset.msg)")
        assert shown == first  # not the later message
        page.click("#x-open")  # not the selected later tick, which is outside the window
        page.wait_for_selector(f'.msg.flash[data-msg="{first[-1]}"]')
        assert problems == []
        page.close()


def test_live_bookkeeping_buckets_open_threads_and_new_identities(browser, tmp_path: Path):
    """Messages land in their own bucket; the open-thread count and new
    identities follow the stream."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        # a message two buckets past the last one opens buckets up to it and lands in its own
        placed = page.evaluate("""() => {
            const b = ex.series.buckets, size = ex.series.bucket_s * 1000;
            const n = b.length, ts = new Date(Date.parse(b[n - 1].ts) + 2 * size + 1).toISOString();
            exploreFrame({ event: 'message', payload: { id: 'm_x', seq: 1e9, thread: 'none',
              from: 'dev', to: 'rev', kind: null, body: 'x', created_at: ts } });
            return [b.length - n, b[b.length - 1].total, b[n - 1].total]; }""")
        assert placed[0] == 2 and placed[1] == 1
        page.wait_for_selector("#x-open-threads:text('1 open')")
        http.patch(f"/v1/threads/{s['thread']}", json={"status": "closed"}, headers=s["dev"])
        page.wait_for_selector("#x-open-threads:text('0 open')")
        _join(http, "newcomer")
        page.wait_for_selector('#x-graph .node[data-agent="newcomer"]')
        assert problems == []
        page.close()


OUT_OF_ORDER = """(thread) => {
  const base = ex.actSeq, at = new Date().toISOString();
  const m = (seq) => ({ event: 'message', payload: { id: 'm_' + seq, seq, thread,
    from: 'dev', to: 'rev', kind: null, body: 'x', created_at: at } });
  exploreFrame(m(base + 2));  // the later send's frame arrives first
  exploreFrame(m(base + 1));
  exploreFrame(m(base + 2));  // and a repeat changes nothing
  const seqs = ex.msgs.map((x) => x.seq);
  return [ex.data.total, ex.series.buckets.reduce((n, b) => n + b.total, 0),
          ex.data.last_message.seq - base, seqs.every((v, i) => i === 0 || seqs[i - 1] < v)];
}"""


def test_message_frames_out_of_seq_order_are_all_counted(browser, tmp_path: Path):
    """Two sends can publish out of seq order; neither may be dropped."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        counts = page.evaluate(OUT_OF_ORDER, s["thread"])
        assert counts == [4, 4, 2, True]  # counted, latest is the newest, kept in seq order
        assert problems == []
        page.close()


def test_the_open_count_is_the_groups_whatever_the_threads_filter(browser, tmp_path: Path):
    """The Threads list may be filtered to closed threads; Explore's count isn't."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.goto(hub.url + "/")
        page.fill("#token-input", "t")
        page.click("#login-form button")
        page.wait_for_selector("#group-select option[value=project]", state="attached")
        page.select_option("#group-select", "project")
        page.select_option("#status-filter", "closed")
        page.wait_for_function(  # the filtered list has landed (and only it may: see loadThreads)
            "() => state.threads.size === 0 && !document.querySelector('#thread-list .hint')"
            " || document.querySelector('#thread-list .hint')?.textContent === 'No threads yet.'"
        )
        page.click("#tab-explore")
        page.wait_for_selector("#x-open-threads:text('1 open')")
        # a reply in a thread this view doesn't know (quiet in the window, filtered out of the
        # Threads list): its recipients come from the hub, not a guess
        assert not page.evaluate(f"() => state.threads.has('{s['thread']}')")
        page.evaluate(f"() => {{ ex.data.threads = ex.data.threads.filter("
                      f"(t) => t.id !== '{s['thread']}'); }}")  # fmt: skip
        http.post("/v1/messages", json={"body": "a reply", "thread": s["thread"]},
                  headers=s["rev"])  # fmt: skip
        page.wait_for_function(
            "() => (document.querySelector('#x-graph .edge[data-pair=\"dev↔rev\"] title')"
            " || {}).textContent?.startsWith('dev ↔ rev: 3 messages (dev 1, rev 2)')"
        )
        http.patch(f"/v1/threads/{s['thread']}", json={"status": "closed"}, headers=s["dev"])
        page.wait_for_selector("#x-open-threads:text('0 open')")
        assert problems == []
        page.close()


def test_a_group_switch_mid_load_never_carries_frames_across(browser, tmp_path: Path):
    """Frames buffered for one group's load must not be replayed onto the next's."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)

        def join_other(name: str) -> dict:
            secret = f"s-{name}-0123456789abcdefghijklmnopqrstuvwxyz"
            proof = compute_proof(secret, "other", name)
            r = http.post("/v1/join", json={"group": "other", "name": name, "proof": proof})
            return {"Authorization": "Bearer " + r.json()["session_token"]}

        odev = join_other("dev")
        join_other("rev")
        http.post("/v1/messages", json={"body": "in other", "to": "rev"}, headers=odev)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        held = []
        page.route("**/v1/admin/activity?group=project*", lambda route: held.append(route))
        page.click('.x-win[data-win="15m"]')  # a project load, held
        page.wait_for_function("() => ex.loading === true")
        http.post("/v1/messages", json={"body": "project, buffered", "thread": s["thread"]},
                  headers=s["dev"])  # fmt: skip
        page.wait_for_function("() => ex.pending.length >= 1")
        page.select_option("#group-select", "other")
        page.wait_for_function("() => ex.data && ex.data.group === 'other' && !ex.loading")
        for r in held:
            r.continue_()
        page.unroute("**/v1/admin/activity?group=project*")
        page.wait_for_timeout(300)
        page.wait_for_selector("#x-total:text-is('1')")
        assert page.evaluate("() => ex.msgs.every((m) => m.preview === 'in other')")
        assert problems == []
        page.close()


def test_the_clicked_message_is_shown_with_its_neighbours_and_opened(browser, tmp_path: Path):
    """The target is any of the thread's window messages; the panel
    shows it highlighted with up to two before and two after."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        for i in range(4):
            http.post("/v1/messages", json={"body": f"more {i}", "thread": s["thread"]},
                      headers=s["dev"])  # fmt: skip
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        oldest = page.evaluate("() => ex.msgs[0].id")
        ids = page.evaluate("() => ex.msgs.map((m) => m.id)")  # six, oldest first
        page.evaluate(f"() => select({{ type: 'thread', id: '{s['thread']}', msg: '{oldest}' }})")
        page.wait_for_selector(f'#x-context .x-msg.target[data-msg="{oldest}"]')
        shown = page.eval_on_selector_all("#x-context .x-msg", "els => els.map(e => e.dataset.msg)")
        assert shown == ids[:3]  # nothing before the oldest; two after
        page.evaluate(f"() => select({{ type: 'thread', id: '{s['thread']}', msg: '{ids[3]}' }})")
        page.wait_for_selector(f'#x-context .x-msg.target[data-msg="{ids[3]}"]')
        shown = page.eval_on_selector_all("#x-context .x-msg", "els => els.map(e => e.dataset.msg)")
        assert shown == ids[1:6]
        page.evaluate(f"() => select({{ type: 'thread', id: '{s['thread']}', msg: '{oldest}' }})")
        page.wait_for_selector(f'#x-context .x-msg.target[data-msg="{oldest}"]')
        page.click("#x-open")
        page.wait_for_selector(f'.msg.flash[data-msg="{oldest}"]')
        assert problems == []
        page.close()


def test_an_external_archive_is_reflected_live(browser, tmp_path: Path):
    """Archiving or deleting threads elsewhere recounts Explore, even in "all" (which
    never refetches on a timer), and the Threads list drops them."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.click('.x-win[data-win="all"]')
        page.wait_for_function("() => document.querySelector('#x-total').textContent === '2'")
        http.patch(f"/v1/threads/{s['thread']}", json={"status": "closed"}, headers=s["dev"])
        page.wait_for_selector("#x-open-threads:text('0 open')")
        r = http.post("/v1/admin/archive", json={"threads": [s["thread"]], "dump": False},
                      headers={"Authorization": "Bearer t"})  # fmt: skip
        assert r.json()["status"] == "deleted"
        page.wait_for_function("() => document.querySelector('#x-total').textContent === '0'")
        assert page.locator("#x-timeline .tick").count() == 0
        assert page.locator("#x-graph .edge").count() == 0
        assert page.evaluate(f"() => !state.threads.has('{s['thread']}')")
        assert problems == []
        page.close()


def test_a_failed_refresh_keeps_what_arrived_meanwhile(browser, tmp_path: Path):
    """Buffered frames are applied to the current snapshot when a reload fails."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.click('.x-win[data-win="all"]')
        page.wait_for_function("() => document.querySelector('#x-total').textContent === '2'")
        held = []
        page.route("**/v1/admin/activity/series?*", lambda route: held.append(route))
        page.evaluate("() => { loadExplore(); }")  # a refresh, its series request held
        page.wait_for_function("() => ex.loading === true")
        http.post("/v1/messages", json={"body": "meanwhile", "thread": s["thread"]},
                  headers=s["dev"])  # fmt: skip
        page.wait_for_function("() => ex.pending.length >= 1")
        for r in held:
            r.fulfill(status=500, body='{"error": "boom"}', content_type="application/json")
        page.unroute("**/v1/admin/activity/series?*")
        page.wait_for_function("() => document.querySelector('#x-total').textContent === '3'")
        http.post("/v1/messages", json={"body": "after", "thread": s["thread"]}, headers=s["dev"])
        page.wait_for_function("() => document.querySelector('#x-total').textContent === '4'")
        previews = page.evaluate("() => ex.msgs.map((m) => m.preview)")
        assert previews[-2:] == ["meanwhile", "after"]
        page.close()  # the forced 500 shows a toast, not a page error
        assert problems == []


def test_a_removed_thread_never_comes_back_from_an_older_response(browser, tmp_path: Path):
    """A thread list or export fetched before an archive must not restore it."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        admin = {"Authorization": "Bearer t"}
        page = browser.new_page()
        problems: list[str] = []
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.goto(hub.url + "/")
        page.fill("#token-input", "t")
        page.click("#login-form button")
        page.wait_for_selector("#group-select option[value=project]", state="attached")
        page.select_option("#group-select", "project")
        page.wait_for_selector(f'li[data-thread="{s["thread"]}"]')
        # an export in flight (opening the thread) and a list in flight (a filter change)
        held = []  # (route, its response fetched now, before the removal), delivered later

        def hold(route):
            held.append((route, route.fetch()))

        page.route("**/v1/admin/export/thread/*", hold)
        page.route("**/v1/admin/threads?*", hold)
        page.click(f'li[data-thread="{s["thread"]}"]')
        page.select_option("#status-filter", "")
        page.wait_for_function("() => state.loadingThread !== null")
        while len(held) < 2:
            page.wait_for_timeout(50)
        http.patch(f"/v1/threads/{s['thread']}", json={"status": "closed"}, headers=s["dev"])
        r = http.post("/v1/admin/archive", json={"threads": [s["thread"]], "dump": False},
                      headers=admin)  # fmt: skip
        assert r.json()["status"] == "deleted"
        page.wait_for_function(f"() => state.removedThreads.has('{s['thread']}')")
        for route, response in held:
            assert response.ok  # both still contain the thread
            route.fulfill(response=response)
        page.unroute("**/v1/admin/export/thread/*")
        page.unroute("**/v1/admin/threads?*")
        page.wait_for_timeout(500)
        assert page.evaluate(f"() => !state.threads.has('{s['thread']}') && state.thread === null")
        assert page.locator(f'li[data-thread="{s["thread"]}"]').count() == 0
        assert page.locator("#thread-view").is_hidden()
        assert problems == []
        page.close()


def test_late_frames_about_a_removed_thread_are_ignored(browser, tmp_path: Path):
    """A send or thread update published after the archive's own frames (publishers
    race after commit) must not resurrect the thread or its traffic."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.click('.x-win[data-win="all"]')
        page.wait_for_function("() => document.querySelector('#x-total').textContent === '2'")
        http.patch(f"/v1/threads/{s['thread']}", json={"status": "closed"}, headers=s["dev"])
        http.post("/v1/admin/archive", json={"threads": [s["thread"]], "dump": False},
                  headers={"Authorization": "Bearer t"})  # fmt: skip
        page.wait_for_function("() => document.querySelector('#x-total').textContent === '0'")
        page.evaluate(
            """(t) => {
            const now = new Date().toISOString();
            applyFrame({ event: 'message', payload: { id: 'm_late', seq: 99, thread: t,
              from: 'dev', to: 'rev', kind: null, body: 'late', created_at: now } });
            applyFrame({ event: 'thread', payload: { id: t, title: 'Parser fix', status: 'open',
              participants: ['dev', 'rev'], last_activity: now } });
        }""",
            s["thread"],
        )
        page.wait_for_timeout(200)
        assert page.inner_text("#x-total") == "0"
        assert page.evaluate("(t) => !state.threads.has(t) && ex.msgs.length === 0",
                             s["thread"])  # fmt: skip
        assert page.locator("#x-graph .edge").count() == 0
        assert problems == []
        page.close()


# pairs and selection


def test_one_undirected_edge_per_pair_and_pulses_run_sender_to_recipient(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        assert page.locator("#x-graph .edge").count() == 1  # dev -> rev and rev -> dev: one path
        assert page.locator('#x-graph .edge[data-pair="dev↔rev"]').count() == 1
        assert page.locator("#x-graph marker").count() == 0  # no arrowheads
        assert " Q" not in page.get_attribute('#x-graph .edge[data-pair="dev↔rev"]', "d")
        # a message from b (rev, sorted second) pulses the path in reverse; one from a doesn't
        page.evaluate("""() => { window.__dirs = [];
          new MutationObserver((ms) => { for (const m of ms) {
            const c = m.target.classList;
            if (c?.contains('pulse')) window.__dirs.push(c.contains('reverse') ? 'rev' : 'fwd');
          } }).observe(document.querySelector('#x-graph'),
                       { subtree: true, attributes: true, attributeFilter: ['class'] }); }""")
        http.post("/v1/messages", json={"body": "r", "thread": s["thread"]}, headers=s["rev"])
        page.wait_for_function("() => window.__dirs.includes('rev')")
        http.post("/v1/messages", json={"body": "d", "thread": s["thread"]}, headers=s["dev"])
        page.wait_for_function("() => window.__dirs.includes('fwd')")
        assert problems == []
        page.close()


def test_background_click_and_escape_deselect(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        empty = "#x-context .hint"
        # a node selects; empty graph space deselects
        page.click('#x-graph .node[data-agent="rev"]')
        page.wait_for_selector("#x-context h3:text('rev')")
        box = page.locator("#x-graph").bounding_box()
        page.mouse.click(box["x"] + 6, box["y"] + 6)  # a corner: no node or edge there
        page.wait_for_selector(empty)
        assert page.evaluate("() => ex.sel") is None
        # an edge selects (the pair, sorted) and a click on it is not a background click
        page.locator('#x-graph .edge[data-pair="dev↔rev"]').click(force=True)
        page.wait_for_selector("#x-context h3:text('dev ↔ rev')")
        assert page.evaluate("() => ex.sel") == {"type": "pair", "a": "dev", "b": "rev"}
        # Escape deselects on the Explore page
        page.keyboard.press("Escape")
        page.wait_for_selector(empty)
        assert page.evaluate("() => ex.sel") is None
        assert problems == []
        page.close()


def test_selection_helpers(browser, tmp_path):
    """selThreads/selAgents: what each selection restricts the views to."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        third = _join(http, "third")
        other = http.post("/v1/messages", headers=third, json={"body": "hi", "to": "dev"})
        other = other.json()["thread"]
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.wait_for_selector('#x-graph .node[data-agent="third"]')
        ask = """(sel) => { const f = (x) => x === null ? null : [...x].sort();
                            return [f(selThreads(sel)), f(selAgents(sel)), f(selKinds(sel))]; }"""
        t = s["thread"]
        assert page.evaluate(ask, {"type": "agent", "name": "dev"}) == [
            sorted([t, other]), ["dev"], None]  # fmt: skip
        assert page.evaluate(ask, {"type": "pair", "a": "dev", "b": "rev"}) == [
            [t], ["dev", "rev"], None]  # fmt: skip
        assert page.evaluate(ask, {"type": "thread", "id": other}) == [
            [other], ["dev", "third"], None]  # fmt: skip
        assert page.evaluate(ask, {"type": "kind", "kind": "request"}) == [None, None, ["request"]]
        assert page.evaluate(ask, {"type": "kind", "kind": ""}) == [None, None, [""]]
        assert page.evaluate(ask, None) == [None, None, None]
        assert problems == []
        page.close()


def test_a_retired_name_and_its_successor_refresh_live(browser, tmp_path):
    """Retiring an identity and a successor taking its name change what's aggregated by
    name; the `identity` frames make the live view recount, with no periodic repair needed."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.click('.x-win[data-win="all"]')  # no periodic refetch in All
        page.wait_for_function("() => ex.win === 'all' && ex.data && !ex.loading")
        old = page.evaluate("() => ex.data.agents.find((a) => a.name === 'dev').joined_at")
        admin = {"Authorization": "Bearer t"}
        r = http.post("/v1/admin/identities/project/dev/retire", headers=admin)
        assert r.status_code == 200, r.text
        page.wait_for_function(
            f"() => ex.data.threads.find((t) => t.id === '{s['thread']}')"
            "?.participants.join() === 'rev'"
        )
        assert page.evaluate("() => ex.data.agents.find((a) => a.name === 'dev').origin") == "agent"
        secret = "s-other-0123456789abcdefghijklmnopqrstuvwxyz"  # the successor: a new secret
        proof = compute_proof(secret, "project", "dev")
        r = http.post("/v1/join", json={"group": "project", "name": "dev", "proof": proof})
        assert r.status_code == 200, r.text
        page.wait_for_function(
            f"() => ex.data.agents.find((a) => a.name === 'dev').joined_at !== '{old}'"
        )
        api = http.get("/v1/admin/activity", params={"group": "project"}, headers=admin).json()
        want = next(a for a in api["agents"] if a["name"] == "dev")
        got = page.evaluate("() => ex.data.agents.find((a) => a.name === 'dev')")
        for key in ("joined_at", "received", "threads", "active"):
            assert got[key] == want[key], key
        # the Threads list follows the retirement too
        page.click("#tab-threads")
        page.wait_for_function(
            f"() => state.threads.get('{s['thread']}')?.participants.join() === 'rev'"
        )
        assert problems == []
        page.close()


# the timeline


def _seed_three(http: httpx.Client) -> dict:
    s = _seed(http)  # dev <-> rev in "Parser fix": a request, then findings
    s["third"] = _join(http, "third")
    s["other"] = http.post("/v1/messages", headers=s["dev"], json={
        "body": "a note for you", "to": "third", "kind": "note", "title": "Other"},
    ).json()["thread"]  # fmt: skip
    return s


def _lanes(page) -> list[str]:
    return page.eval_on_selector_all("#x-timeline .lane-label[data-lane]",
                                     "(els) => els.map((e) => e.dataset.lane)")  # fmt: skip


def test_axis_has_clock_aligned_marks_and_grid_lines(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        _seed(http)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        problems: list[str] = []
        _open(page, hub.url, problems)
        labels = page.locator("#x-timeline .axis-label")
        assert 3 <= labels.count() <= 7
        assert page.locator("#x-timeline .grid").count() == labels.count()
        # grid lines are drawn before the lanes, so ticks sit on top
        order = page.eval_on_selector_all(
            "#x-timeline > *", "(els) => els.map((e) => e.getAttribute('class'))"
        )
        assert order.index("grid") < order.index("lane-line") < order.index("tick")
        # the step: the largest giving at least the wanted count, aligned to the local clock
        step, aligned = page.evaluate("""() => {
          const t1 = Date.parse('2026-10-10T12:34:56Z'), t0 = t1 - 3600e3;
          const { step, marks } = axisMarks(t0, t1, 950);  // wants 5
          return [step.ms, marks.every((t) => new Date(t).getMinutes() % 10 === 0
                                              && new Date(t).getSeconds() === 0)]; }""")
        assert (step, aligned) == (10 * 60e3, True)  # 6 marks; 15 min would give 4
        week = page.evaluate("""() => axisMarks(Date.parse('2026-10-01T00:30:00Z'),
                                Date.parse('2026-10-08T00:00:00Z'), 950).step""")
        assert week["days"] == 1
        # the leftmost label carries the date; the others, inside a day, only the time
        first, other = page.evaluate("""() => {
          const t = Date.parse('2026-10-10T12:00:00Z');
          const st = { ms: 600e3 };
          return [axisLabel(t, st, 3600e3, true), axisLabel(t, st, 3600e3, false)]; }""")
        assert first != other and first.endswith(other) and "Oct" in first
        assert problems == []
        page.close()


def test_lane_mode_toggles_persists_and_follows_the_selection(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed_three(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.wait_for_selector('#x-graph .node[data-agent="third"]')
        assert sorted(_lanes(page)) == sorted([s["thread"], s["other"]])
        # threads mode: an agent leaves its threads, a pair the shared ones
        page.click('#x-graph .node[data-agent="rev"]')
        page.wait_for_function("() => ex.sel?.name === 'rev'")
        assert _lanes(page) == [s["thread"]]
        page.locator('#x-graph .edge[data-pair="dev↔third"]').click(force=True)
        page.wait_for_function("() => ex.sel?.type === 'pair'")
        assert _lanes(page) == [s["other"]]
        assert page.locator("#x-timeline .tick").count() == 1
        # agents mode: the pair's two agents; a lane label selects its agent
        page.click('.x-lane[data-lanes="agents"]')
        assert page.get_attribute('.x-lane[data-lanes="agents"]', "aria-pressed") == "true"
        assert sorted(_lanes(page)) == ["dev", "third"]
        assert page.locator("#x-timeline .tick").count() == 1  # dev's note, in dev's lane
        page.locator('#x-timeline .lane-label[data-lane="third"]').click()
        page.wait_for_function("() => ex.sel?.type === 'agent' && ex.sel.name === 'third'")
        assert _lanes(page) == ["third"]
        page.keyboard.press("Escape")
        page.wait_for_function("() => ex.sel === null")
        assert sorted(_lanes(page)) == ["dev", "rev", "third"]
        assert page.locator("#x-timeline .density").count() > 0  # by sender, unrestricted
        # persisted: a reload comes back in agents mode
        page.reload()
        page.wait_for_selector('#x-graph .node[data-agent="third"]')
        assert page.evaluate("() => ex.lanes") == "agents"
        assert page.get_attribute('.x-lane[data-lanes="agents"]', "aria-pressed") == "true"
        assert sorted(_lanes(page)) == ["dev", "rev", "third"]
        assert problems == []
        page.close()


def test_a_kind_filters_ticks_not_lanes_and_turns_density_off(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed_three(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.wait_for_selector('#x-graph .node[data-agent="third"]')
        assert page.locator("#x-timeline .density").count() > 0
        assert page.locator("#x-timeline .tick").count() == 3
        page.locator(".x-kind-legend button", has_text="request").click()
        page.wait_for_function("() => ex.sel?.type === 'kind'")
        assert sorted(_lanes(page)) == sorted([s["thread"], s["other"]])  # lanes unchanged
        ticks = page.locator("#x-timeline .tick")
        assert ticks.count() == 1
        request_id = page.evaluate("() => ex.msgs.find((m) => m.kind === 'request').id")
        assert ticks.first.get_attribute("data-msg") == request_id
        assert page.locator("#x-timeline .density").count() == 0
        page.click('.x-lane[data-lanes="agents"]')  # both modes
        assert page.locator("#x-timeline .tick").count() == 1
        assert page.locator("#x-timeline .density").count() == 0
        assert problems == []
        page.close()


def test_hovering_a_tick_shows_the_infobox(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        _seed_three(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.wait_for_selector('#x-graph .node[data-agent="third"]')
        tip = page.locator("#x-tip")
        assert tip.is_hidden()
        assert page.locator("#x-timeline .tick title").count() == 0  # the infobox replaces them
        note = page.evaluate("() => ex.msgs.find((m) => m.kind === 'note').id")  # its own lane
        box = page.locator(f'#x-timeline .tick[data-msg="{note}"]').bounding_box()
        page.mouse.move(box["x"] + 0.5, box["y"] + box["height"] / 2)
        tip.wait_for(state="visible")
        text = tip.inner_text()
        for part in ("a note for you", "dev → third", "Other", "note", "click for details"):
            assert part in text, part
        card = page.locator(".x-timeline-card").bounding_box()
        t = tip.bounding_box()
        assert card["x"] <= t["x"] and t["x"] + t["width"] <= card["x"] + card["width"]
        assert card["y"] <= t["y"] and t["y"] + t["height"] <= card["y"] + card["height"]
        page.mouse.move(card["x"] + 5, card["y"] + 5)  # off the tick
        tip.wait_for(state="hidden")
        # a reply is shown as one (the findings tick lies on top of the request's)
        last = page.evaluate("() => ex.msgs.find((m) => m.kind === 'findings').id")
        box = page.locator(f'#x-timeline .tick[data-msg="{last}"]').bounding_box()
        page.mouse.move(box["x"] + 0.5, box["y"] + box["height"] / 2)
        tip.wait_for(state="visible")
        assert "rev (reply)" in tip.inner_text()
        assert problems == []
        page.close()


# axis and infobox edge cases

LOCAL = """(marks) => marks.map((t) => { const d = new Date(t);
  return [d.getDate(), d.getHours(), d.getMinutes()]; })"""


@pytest.mark.parametrize("tz", ["America/New_York", "Europe/London", "UTC"])
def test_axis_marks_stay_on_the_local_clock_across_dst(browser, tmp_path, tz):
    """Each mark is built from local calendar fields, so marks after a DST change stay on the
    hour (or midnight); spring and fall."""
    page = browser.new_page(timezone_id=tz)
    page.goto("about:blank")
    js = (Path(__file__).parents[2] / "src/agentbus/hub/ui/app.js").read_text()
    page.add_script_tag(content="const LABEL_W = 150;\n" + _axis_source(js))

    def marks(t0, t1, width):
        out = page.evaluate(f"""() => {{ const r = axisMarks(Date.parse('{t0}'),
            Date.parse('{t1}'), {width}); return [r.step, r.marks]; }}""")
        return out[0], page.evaluate(LOCAL, out[1])

    # US spring forward is 2026-03-08, fall back 2026-11-01; the UK's are 03-29 and 10-25
    for t0, t1 in [("2026-03-06T00:00:00", "2026-03-13T00:00:00"),
                   ("2026-03-27T00:00:00", "2026-04-03T00:00:00"),
                   ("2026-10-23T00:00:00", "2026-10-30T00:00:00"),
                   ("2026-10-30T00:00:00", "2026-11-06T00:00:00")]:  # fmt: skip
        step, local = marks(t0 + "Z", t1 + "Z", 950)
        assert step == {"days": 1, "min": 23 * 3600e3}
        assert all((h, m) == (0, 0) for _, h, m in local), (tz, t0, local)
    for t0, t1 in [("2026-03-07T17:00:00Z", "2026-03-09T04:00:00Z"),
                   ("2026-10-31T17:00:00Z", "2026-11-02T04:00:00Z"),
                   ("2026-03-28T17:00:00Z", "2026-03-30T04:00:00Z")]:  # fmt: skip
        step, local = marks(t0, t1, 950)
        assert step["ms"] == 6 * 3600e3
        assert all(h % 6 == 0 and m == 0 for _, h, m in local), (tz, t0, local)
    page.close()


def test_axis_marks_in_the_repeated_fall_hour(browser, tmp_path):
    """01:00-02:00 happens twice on 2026-11-01 in New York. A window inside the second
    occurrence gets its marks; one spanning both gets both, in order, without duplicates."""
    page = browser.new_page(timezone_id="America/New_York")
    page.goto("about:blank")
    js = (Path(__file__).parents[2] / "src/agentbus/hub/ui/app.js").read_text()
    page.add_script_tag(content="const LABEL_W = 150;\n" + _axis_source(js))

    def marks(t0: str, t1: str) -> tuple[dict, list[int]]:
        return page.evaluate(f"""() => {{ const r = axisMarks(Date.parse('{t0}'),
            Date.parse('{t1}'), 950); return [r.step, r.marks]; }}""")

    for offset in ("-04:00", "-05:00"):  # the first occurrence (EDT), then the second (EST)
        step, got = marks(f"2026-11-01T01:10:00{offset}", f"2026-11-01T01:20:00{offset}")
        assert step["ms"] == 120e3 and len(got) == 6, (offset, got)
        assert page.evaluate(LOCAL, got) == [[1, 1, m] for m in range(10, 21, 2)]
    step, got = marks("2026-11-01T00:50:00-04:00", "2026-11-01T01:30:00-05:00")  # 1 h 40 min
    assert got == sorted(set(got))
    local = page.evaluate(LOCAL, got)
    assert step["ms"] == 15 * 60e3
    assert local == [[1, 1, 0], [1, 1, 15], [1, 1, 30], [1, 1, 45],  # EDT
                     [1, 1, 0], [1, 1, 15], [1, 1, 30]]  # EST, an hour later  # fmt: skip
    page.close()


def _axis_source(js: str) -> str:
    """The axis functions alone, so the DST test runs them without a hub."""
    start = js.index("// Axis steps, aligned to the local wall clock.")
    return js[start : js.index("function renderTimeline() {")]


def test_axis_work_is_bounded_for_long_windows(browser, tmp_path):
    """The step is chosen by arithmetic; only a couple of steps' marks are built."""
    page = browser.new_page()
    page.goto("about:blank")
    js = (Path(__file__).parents[2] / "src/agentbus/hub/ui/app.js").read_text()
    page.add_script_tag(content="const LABEL_W = 150;\n" + _axis_source(js))
    for years in (1, 10, 50):
        tried, n, step = page.evaluate(f"""() => {{ const t1 = Date.parse('2026-10-10T00:00:00Z');
            const r = axisMarks(t1 - {years} * 366 * 86400e3, t1, 950);
            return [r.tried, r.marks.length, r.step]; }}""")
        assert n >= 5 and tried <= 3 * 200, (years, tried, step)
    # and a 15-second brush still gets marks
    n = page.evaluate("() => axisMarks(0, 15e3, 950).marks.length")
    assert n >= 3
    page.close()


def test_long_unbroken_text_stays_inside_the_infobox(browser, tmp_path):
    """Titles up to 200 characters with no spaces, and previews, wrap (and clamp) inside
    the box, and the box stays inside the card."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        _join(http, "third")
        http.post("/v1/messages", headers=s["dev"], json={
            "body": "X" * 400, "to": "third", "kind": "K" * 40, "title": "W" * 200})  # fmt: skip
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.wait_for_selector('#x-graph .node[data-agent="third"]')
        mid = page.evaluate("() => ex.msgs.find((m) => m.to === 'third').id")
        box = page.locator(f'#x-timeline .tick[data-msg="{mid}"]').bounding_box()
        page.mouse.move(box["x"] + 0.5, box["y"] + box["height"] / 2)
        tip = page.locator("#x-tip")
        tip.wait_for(state="visible")
        # text either wraps inside its line or is clipped there (ellipsis, line clamp)
        overflow = page.evaluate("""() => { const t = document.querySelector('#x-tip');
          const clipped = (c) => getComputedStyle(c).overflow === 'hidden';
          return [t.scrollWidth - t.clientWidth, t.scrollHeight - t.clientHeight,
                  ...[...t.children].map((c) => clipped(c) ? 0 : c.scrollWidth - c.clientWidth),
                  ...[...t.children].map((c) => c.getBoundingClientRect().right
                                                - t.getBoundingClientRect().right)]; }""")
        assert all(o <= 1 for o in overflow), overflow
        card = page.locator(".x-timeline-card").bounding_box()
        t = tip.bounding_box()
        assert card["x"] <= t["x"] and t["x"] + t["width"] <= card["x"] + card["width"]
        assert card["y"] <= t["y"] and t["y"] + t["height"] <= card["y"] + card["height"]
        assert problems == []
        page.close()


# the details panel and the Threads page filters


def _rows(page) -> list[str]:
    return page.eval_on_selector_all("#thread-list li[data-thread]",
                                     "(els) => els.map((e) => e.dataset.thread)")  # fmt: skip


def _chips(page) -> list[str]:
    return page.eval_on_selector_all("#thread-chips .chip > span:first-child",
                                     "(els) => els.map((e) => e.textContent)")  # fmt: skip


def test_agent_and_pair_panels_link_to_filtered_threads(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed_three(http)  # "Parser fix" dev+rev, "Other" dev+third
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.wait_for_selector('#x-graph .node[data-agent="third"]')
        # agent: stats, no lists, one link
        page.click('#x-graph .node[data-agent="dev"]')
        page.wait_for_selector("#x-context h3:text('dev')")
        text = page.inner_text("#x-context")
        for part in ("joined", "sent", "received", "threads it's in", "last sent", "last received"):
            assert part in text, part
        assert page.locator("#x-context ul, #x-context li").count() == 0
        page.click("#x-link")  # "Threads with dev"
        page.wait_for_selector("#tab-threads[aria-selected=true]")
        page.wait_for_function("() => document.querySelectorAll('#thread-list li[data-thread]')"
                               ".length === 2")  # fmt: skip
        assert _chips(page)[0] == "with: dev"
        assert page.evaluate("() => state.threadFilter.since") is not None  # the 1 h window
        assert len(_chips(page)) == 2  # with: dev, and the window
        # the pair: "between", and the any/all switch changes the list
        page.click("#tab-explore")
        page.locator('#x-graph .edge[data-pair="dev↔rev"]').click(force=True)
        page.wait_for_selector("#x-context h3:text('dev ↔ rev')")
        text = page.inner_text("#x-context")
        assert "2 messages: dev 1, rev 1" in text and "first" in text and "last" in text
        page.click("#x-link")
        page.wait_for_function("() => document.querySelectorAll('#thread-list li[data-thread]')"
                               ".length === 1")  # fmt: skip
        assert _rows(page) == [s["thread"]]
        assert _chips(page)[0] == "between: dev, rev"
        page.click("#chip-match")  # all -> any
        page.wait_for_function("() => document.querySelectorAll('#thread-list li[data-thread]')"
                               ".length === 2")  # fmt: skip
        assert _chips(page)[0] == "with: dev, rev"
        assert problems == []
        page.close()


def test_chips_remove_one_by_one_and_frames_respect_the_filter(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed_three(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.click("#tab-threads")
        page.evaluate("() => gotoThreads({ agents: ['rev'], kinds: ['request'] })")
        page.wait_for_function("() => document.querySelectorAll('#thread-list li[data-thread]')"
                               ".length === 1")  # fmt: skip
        assert _chips(page) == ["with: rev", "kind: request"]
        # a new thread between dev and third doesn't pass "with: rev": no row, no reload
        reloads = page.evaluate("() => { window.__loads = 0; const real = window.loadThreads;"
                                " window.loadThreads = (...a) => { window.__loads++;"
                                " return real(...a); }; return 0; }")  # fmt: skip
        assert reloads == 0
        http.post("/v1/messages", headers=s["dev"], json={"body": "x", "to": "third",
                                                          "kind": "request"})  # fmt: skip
        page.wait_for_timeout(600)
        assert _rows(page) == [s["thread"]] and page.evaluate("() => window.__loads") == 0
        # one with rev passes the agents test; under a kind filter the hub decides
        t = http.post(
            "/v1/messages", headers=s["dev"], json={"body": "y", "to": "rev", "kind": "request"}
        ).json()["thread"]
        page.wait_for_function(f"() => state.threads.has('{t}')")
        assert set(_rows(page)) == {s["thread"], t}
        untagged = http.post("/v1/messages", headers=s["dev"], json={"body": "z", "to": "rev"})
        untagged = untagged.json()["thread"]
        page.wait_for_function("() => window.__loads >= 2")
        page.wait_for_timeout(300)
        assert untagged not in _rows(page)  # the reload knows it has no request
        # chips come off one at a time
        page.click('#thread-chips .chip:has-text("kind: request") button')
        page.wait_for_function(f"() => state.threads.has('{untagged}')")
        assert _chips(page) == ["with: rev"]
        page.click('#thread-chips .chip:has-text("with: rev") button')
        page.wait_for_function(f"() => state.threads.has('{s['other']}')")
        assert _chips(page) == [] and page.locator("#thread-chips").is_hidden()
        assert problems == []
        page.close()


def test_a_time_filtered_thread_jumps_marks_and_dims_but_hides_nothing(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)  # two messages before the range
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.wait_for_timeout(20)
        since = page.evaluate("() => new Date().toISOString()")
        page.wait_for_timeout(20)
        inside = [http.post("/v1/messages", json={"body": f"in {i}", "thread": s["thread"]},
                            headers=s["dev"]).json()["message_id"] for i in range(2)]  # fmt: skip
        page.click("#tab-threads")
        page.evaluate(f"() => gotoThreads({{ thread: '{s['thread']}', since: '{since}' }})")
        page.wait_for_selector(f'.msg.range-start[data-msg="{inside[0]}"]')
        assert page.locator(".msg").count() == 4  # nothing hidden
        assert page.locator(".msg.out-of-range").count() == 2
        assert page.inner_text("#range-count").startswith("2 of 4 messages since")
        assert (
            page.locator(f'#thread-list li[data-thread="{s["thread"]}"] .in-range').inner_text()
            == "2 in range"
        )
        # a live message in an open-ended range: counted, not dimmed, and the row's count grows
        http.post("/v1/messages", json={"body": "live", "thread": s["thread"]}, headers=s["rev"])
        page.wait_for_function("() => document.querySelector('#range-count')"
                               ".textContent.startsWith('3 of 5')")  # fmt: skip
        assert page.locator(".msg.out-of-range").count() == 2
        page.wait_for_function(
            f'() => document.querySelector(\'#thread-list li[data-thread="{s["thread"]}"]'
            f" .in-range')?.textContent === '3 in range'"
        )
        # still marked after a moment (not the two-second flash)
        page.wait_for_timeout(2200)
        assert page.locator(f'.msg.range-start[data-msg="{inside[0]}"]').count() == 1
        # "show all": undimmed and unmarked, the chip stays
        page.click("#range-show-all")
        assert page.locator(".msg.out-of-range, .msg.range-start").count() == 0
        assert page.locator("#range-banner").is_hidden()
        assert len(_chips(page)) == 1
        # a clicked message wins over the range start
        first = page.evaluate("() => state.thread.messages[0].id")
        page.evaluate(f"() => gotoThreads({{ thread: '{s['thread']}', msg: '{first}',"
                      f" since: '{since}' }})")  # fmt: skip
        page.wait_for_selector(f'.msg.flash[data-msg="{first}"]')
        assert page.locator(".msg.range-start").count() == 0
        assert page.locator(".msg.out-of-range").count() == 2  # still dimmed
        assert problems == []
        page.close()


def test_the_kind_panel_is_stats_with_a_link(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed_three(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.wait_for_selector('#x-graph .node[data-agent="third"]')
        page.locator(".x-kind-legend button", has_text="request").click()
        page.wait_for_selector("#x-context h3:text('Kind: request')")
        text = page.inner_text("#x-context")
        assert "1 message, 33% of the window" in text  # of three
        assert "threads" in text and "last" in text and "dev" in text
        # live: another request from rev
        http.post("/v1/messages", json={"body": "and this", "thread": s["thread"],
                                        "kind": "request"}, headers=s["rev"])  # fmt: skip
        page.wait_for_function("() => document.querySelector('#x-context').innerText"
                               ".includes('2 messages, 50% of the window')")  # fmt: skip
        assert page.evaluate("() => ex.data.kind_stats.request.by_sender") == {"dev": 1, "rev": 1}
        page.click("#x-link")
        page.wait_for_function("() => document.querySelectorAll('#thread-list li[data-thread]')"
                               ".length === 1")  # fmt: skip
        assert _chips(page)[0] == "kind: request" and _rows(page) == [s["thread"]]
        assert problems == []
        page.close()


# frames, filters and revisions


def test_a_reopened_or_joined_historical_thread_appears(browser, tmp_path):
    """Thread frames also follow a close, reopen, join or leave; under a time filter a
    thread with earlier in-range messages can start to match, and the hub decides."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        third = _join(http, "third")
        admin = {"Authorization": "Bearer t"}
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        since = page.evaluate("() => new Date(Date.now() - 600e3).toISOString()")
        until = page.evaluate("() => new Date().toISOString()")
        http.patch(f"/v1/admin/threads/{s['thread']}", json={"status": "closed"}, headers=admin)
        page.click("#tab-threads")
        page.evaluate(f"() => gotoThreads({{ since: '{since}', until: '{until}' }})")
        page.select_option("#status-filter", "open")
        page.wait_for_function(
            "() => state.threadFilter.status === 'open' && !state.threadsLoading"
        )
        page.wait_for_selector("#thread-list .hint")
        assert _rows(page) == []
        http.patch(f"/v1/admin/threads/{s['thread']}", json={"status": "open"}, headers=admin)
        page.wait_for_function(f"() => state.threads.has('{s['thread']}')")
        assert (
            page.locator(f'#thread-list li[data-thread="{s["thread"]}"] .in-range').inner_text()
            == "2 in range"
        )
        # joining: "with: third" in the same past range
        page.evaluate(f"() => gotoThreads({{ agents: ['third'], since: '{since}',"
                      f" until: '{until}' }})")  # fmt: skip
        page.wait_for_selector("#thread-list .hint")
        r = http.post(f"/v1/threads/{s['thread']}/participants", headers=third)
        assert r.status_code == 200, r.text
        page.wait_for_function(f"() => state.threads.has('{s['thread']}')")
        assert problems == []
        page.close()


def test_frames_racing_a_list_response_are_applied_after_it(browser, tmp_path):
    """A list fetched before a message must not overwrite the frame that counted it."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.click("#tab-threads")
        since = page.evaluate("() => new Date(Date.now() - 600e3).toISOString()")
        held = []
        page.route("**/v1/admin/threads?*", lambda route: held.append((route, route.fetch())))
        page.evaluate(f"() => gotoThreads({{ since: '{since}' }})")
        while not held:
            page.wait_for_timeout(50)
        http.post("/v1/messages", json={"body": "three", "thread": s["thread"]}, headers=s["dev"])
        page.wait_for_function("() => state.threadFrames.length > 0")  # it waits for the list
        route, response = held[0]
        assert [t["message_count"] for t in response.json()] == [2]  # fetched before it
        route.fulfill(response=response)
        page.unroute("**/v1/admin/threads?*")
        page.wait_for_function(f"() => state.threads.get('{s['thread']}')?.message_count === 3")
        assert page.evaluate(f"() => state.threads.get('{s['thread']}').in_range") == 3
        assert problems == []
        page.close()


def test_stale_and_equal_time_frames_are_ordered_by_rev(browser, tmp_path):
    """Same-timestamp frames with counts 3, 2, 4 (in that arrival order) leave count 4
    and in_range 4, never an older count or a double-counted delta."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.click("#tab-threads")
        since = page.evaluate("() => new Date(Date.now() - 600e3).toISOString()")
        page.evaluate(f"() => gotoThreads({{ since: '{since}' }})")
        t = s["thread"]
        page.wait_for_function(
            f"() => state.threads.get('{t}')?.in_range === 2 && !state.threadsLoading"
        )
        out = page.evaluate(f"""() => {{
          const row = state.threads.get('{t}'), r = row.rev, at = row.last_activity;
          const frame = (n, rev) => ({{ ...row, message_count: n, rev, last_activity: at }});
          for (const [n, rev] of [[3, r + 2], [2, r + 1], [4, r + 3]]) {{
            applyThreadsFrame({{ event: 'thread', payload: frame(n, rev) }});
          }}
          const same = {{ ...frame(9, r + 3), status: 'closed' }};
          applyThreadsFrame({{ event: 'thread', payload: same }});
          const now = state.threads.get('{t}');
          return [now.message_count, now.in_range, now.status]; }}""")
        assert out == [4, 4, "open"]  # the equal-rev frame (a different body) is ignored too
        assert problems == []
        page.close()


def test_the_details_panel_follows_live_changes(browser, tmp_path):
    """Delivery, presence and thread frames redraw the selection's panel."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)  # rev has one unread ("please review")
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.click('#x-graph .node[data-agent="rev"]')
        page.wait_for_selector("#x-agent-status:has-text('unread 1 · leased 0')")
        got = http.get("/v1/inbox", headers=s["rev"]).json()  # leases it
        page.wait_for_selector("#x-agent-status:has-text('unread 1 · leased 1')")
        http.post(f"/v1/deliveries/{got['delivery_id']}/ack", headers=s["rev"])
        page.wait_for_selector("#x-agent-status:has-text('unread 0 · leased 0')")
        # a thread's status
        page.locator("#x-timeline .lane-label", has_text="Parser fix").first.click()
        page.wait_for_selector("#x-context .x-sub:has-text('open ·')")
        http.patch(f"/v1/threads/{s['thread']}", json={"status": "closed"}, headers=s["dev"])
        page.wait_for_selector("#x-context .x-sub:has-text('closed ·')")
        assert problems == []
        page.close()


def test_navigating_with_a_thread_open_applies_the_new_range(browser, tmp_path):
    """A link without a thread still re-renders the open thread's range view, and "show
    all" for one range doesn't hide a different one."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.click("#tab-threads")
        page.wait_for_timeout(20)
        since = page.evaluate("() => new Date().toISOString()")
        page.wait_for_timeout(20)
        http.post("/v1/messages", json={"body": "in", "thread": s["thread"]}, headers=s["dev"])
        page.evaluate(f"() => gotoThreads({{ thread: '{s['thread']}', since: '{since}' }})")
        page.wait_for_selector("#range-banner:not([hidden])")
        assert page.locator(".msg.out-of-range").count() == 2
        page.evaluate("() => gotoThreads({ agents: ['rev'] })")  # no thread: it stays open
        page.wait_for_selector("#range-banner", state="hidden")
        assert page.locator(".msg.out-of-range, .msg.range-start").count() == 0
        assert page.evaluate("() => state.thread !== null")
        # show all for one range, then a different range: shown again
        page.evaluate(f"() => setThreadFilter({{ since: '{since}' }})")
        page.wait_for_selector("#range-banner:not([hidden])")
        page.click("#range-show-all")
        assert page.locator(".msg.out-of-range").count() == 0
        earlier = page.evaluate(f"() => new Date(Date.parse('{since}') - 1).toISOString()")
        page.evaluate(f"() => setThreadFilter({{ since: '{earlier}' }})")
        page.wait_for_selector("#range-banner:not([hidden])")
        assert page.locator(".msg.out-of-range").count() == 2
        assert page.locator(".msg.range-start").count() == 1
        assert problems == []
        page.close()


def test_stale_thread_frames_reach_no_consumer(browser, tmp_path):
    """The open thread's header and Explore order frames against their own
    snapshots, so an older summary arriving last changes neither; a frame a list snapshot
    already holds still reaches the open thread."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        t = s["thread"]
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.click(f'#x-timeline .lane-label[data-lane="{t}"]')
        page.wait_for_selector("#x-context .x-sub:has-text('open ·')")
        stale = (
            f"() => {{ const p = {{ ...state.threads.get('{t}'), rev: 1, status: 'closed',"
            " title: 'old' }; applyFrame({ event: 'thread', payload: p }); }"
        )
        page.evaluate(stale)
        page.wait_for_timeout(100)
        assert page.evaluate(f"() => ex.data.threads.find((x) => x.id === '{t}').status") == "open"
        assert page.inner_text("#x-open-threads").startswith("1 open")
        assert "open ·" in page.inner_text("#x-context")
        # the open thread's header
        page.evaluate(f"() => gotoThreads({{ thread: '{t}' }})")
        page.wait_for_selector("#thread-status:text('open')")
        page.evaluate(stale)
        page.wait_for_timeout(100)
        assert page.inner_text("#thread-status") == "open"
        assert page.inner_text("#thread-title") == "Parser fix"
        # a rename while a list request is in flight: the list waits for its snapshot, the
        # open thread applies it at once (its own order)
        held = []
        page.route("**/v1/admin/threads?*", lambda route: held.append((route, route.fetch())))
        page.evaluate("() => setThreadFilter({ status: '' })")
        while not held:
            page.wait_for_timeout(50)
        http.patch(f"/v1/threads/{t}", json={"title": "Renamed"}, headers=s["dev"])
        page.wait_for_selector("#thread-title:text('Renamed')")
        route, response = held[0]
        route.fulfill(response=response)
        page.unroute("**/v1/admin/threads?*")
        page.wait_for_function(f"() => state.threads.get('{t}')?.title === 'Renamed'"
                               " && !state.threadsLoading")  # fmt: skip
        assert page.inner_text("#thread-title") == "Renamed"
        assert problems == []
        page.close()


def test_a_failed_resync_still_applies_what_raced_it(browser, tmp_path):
    """Summaries (and messages) held for an export that then fails still reach
    the thread view that is open."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        t = s["thread"]
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.evaluate(f"() => gotoThreads({{ thread: '{t}' }})")
        page.wait_for_selector("#thread-title:text('Parser fix')")
        held = []
        page.route("**/v1/admin/export/thread/*", lambda route: held.append(route))
        page.evaluate(f"() => {{ openThread('{t}', null, {{ resync: true }}); }}")
        while not held:
            page.wait_for_timeout(50)
        http.patch(f"/v1/threads/{t}", json={"title": "During failed export"}, headers=s["dev"])
        http.post("/v1/messages", json={"body": "raced", "thread": t}, headers=s["rev"])
        page.wait_for_function(f"() => state.threads.get('{t}')?.title === 'During failed export'")
        page.wait_for_function("() => state.pendingThreadFrames.length > 0")
        held[0].fulfill(status=503, body='{"error": "unavailable"}')
        page.unroute("**/v1/admin/export/thread/*")
        page.wait_for_selector("#thread-title:text('During failed export')")
        page.wait_for_selector('.msg:has-text("raced")')
        assert page.evaluate("() => [state.loadingThread, state.pendingThreadFrames.length,"
                             " state.pendingMsgs.length]") == [None, 0, 0]  # fmt: skip
        problems = [p for p in problems if "503" not in p]
        assert problems == []
        page.close()


def test_a_stale_open_summary_cannot_reopen_a_quiet_closed_thread(browser, tmp_path):
    """Explore has a baseline for every thread, so the open count can't be
    raised by an older summary of a closed thread outside the window."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        captured = page.evaluate(f"() => ({{ ...state.threads.get('{s['thread']}') }})")
        assert captured["status"] == "open"
        http.patch(f"/v1/threads/{s['thread']}", json={"status": "closed"}, headers=s["dev"])
        page.wait_for_timeout(20)
        cut = page.evaluate("() => new Date().toISOString()")  # the window starts after it
        page.wait_for_timeout(20)
        http.post("/v1/messages", headers=s["dev"], json={"body": "b", "to": "rev", "title": "B"})
        page.wait_for_selector("#x-open-threads:text('1 open')")

        def narrow(route):  # a fresh snapshot whose window leaves the closed thread out
            url = route.request.url
            route.continue_(url=url + ("&" if "?" in url else "?") + f"since={cut}")

        page.route("**/v1/admin/activity?*", narrow)
        page.evaluate("() => loadExplore()")
        page.wait_for_function(
            f"() => !ex.loading && ex.data && ex.data.threads.length === 1"
            f" && !ex.data.threads.some((x) => x.id === '{s['thread']}')"
        )
        page.unroute("**/v1/admin/activity?*")
        page.evaluate("(p) => applyFrame({ event: 'thread', payload: p })", captured)
        page.wait_for_timeout(100)
        assert page.inner_text("#x-open-threads").startswith("1 open")
        assert not page.evaluate(f"() => ex.openThreads.has('{s['thread']}')")
        assert problems == []
        page.close()


# the motion palette. Classes and elements, never timing.

WATCH_MOTION = """() => { window.__motion = new Set();
  const note = (el) => { for (const c of ['ping', 'arrive', 'leave', 'pulse', 'landing', 'lit',
      'blink', 'flash', 'grow', 'slide']) if (el.classList?.contains(c))
        window.__motion.add((el.dataset?.agent || el.dataset?.lane || el.id
                             || el.getAttribute?.('class').split(' ')[0]) + ':' + c); };
  new MutationObserver((ms) => { for (const m of ms) {
    if (m.type === 'attributes') note(m.target);
    for (const n of m.addedNodes || []) { if (n.nodeType !== 1) continue;
      if (n.classList.contains('ring')) window.__motion.add(n.dataset.ring + ':ring');
      note(n); n.querySelectorAll('*').forEach(note); } } })
    .observe(document.querySelector('#explore'),
             { subtree: true, childList: true, attributes: true, attributeFilter: ['class'] }); }"""


def _motion(page) -> set[str]:
    return set(page.evaluate("() => [...window.__motion]"))


def test_a_message_moves_the_palette(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.evaluate(WATCH_MOTION)
        http.post("/v1/messages", json={"body": "more", "thread": s["thread"]}, headers=s["dev"])
        page.wait_for_selector("#x-total:text-is('3')")  # the tween ends on the right number
        seen = _motion(page)
        for want in ("dev:ping", "rev:ring", "edge:pulse", "tick:landing", f"{s['thread']}:lit",
                     "now:blink", "x-tile:flash", "x-mode:blink", "x-last:slide"):  # fmt: skip
            assert want in seen, (want, seen)
        # a delivery frame (rev reads its inbox) flashes the unread tile
        page.evaluate("() => window.__motion.clear()")
        got = http.get("/v1/inbox", headers=s["rev"]).json()
        http.post(f"/v1/deliveries/{got['delivery_id']}/ack", headers=s["rev"])
        page.wait_for_selector("#x-unread-total:text-is('1')")  # dev still has rev's reply
        assert "x-tile:flash" in _motion(page)
        # presence: leaving, then coming back
        page.evaluate("() => window.__motion.clear()")
        http.post("/v1/sessions/end", headers=s["rev"])
        page.wait_for_function("() => window.__motion.has('rev:leave')")
        _join(http, "rev")
        page.wait_for_function("() => window.__motion.has('rev:arrive')")
        assert problems == []
        page.close()


def test_a_burst_rings_a_recipient_once(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.evaluate("""() => { window.__rings = 0; new MutationObserver((ms) => {
          for (const m of ms) for (const n of m.addedNodes) if (n.classList?.contains('ring'))
            window.__rings++; }).observe(document.querySelector('#x-graph'),
                                         { childList: true }); }""")
        for i in range(4):
            http.post("/v1/messages", json={"body": f"b{i}", "thread": s["thread"]},
                      headers=s["dev"])  # fmt: skip
        page.wait_for_selector("#x-total:text-is('6')")
        assert 1 <= page.evaluate("() => window.__rings") <= 2  # coalesced, not four
        assert problems == []
        page.close()


def test_no_motion_under_reduced_motion_or_while_hidden(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        for mode in ("reduce", "hidden"):
            page = browser.new_page(
                reduced_motion="reduce" if mode == "reduce" else "no-preference"
            )
            problems: list[str] = []
            _open(page, hub.url, problems)
            if mode == "hidden":
                page.evaluate("""() => { Object.defineProperty(document, 'hidden',
                  { configurable: true, get: () => true });
                  Object.defineProperty(document, 'visibilityState',
                  { configurable: true, get: () => 'hidden' }); }""")
            page.evaluate(WATCH_MOTION)
            total = int(page.inner_text("#x-total"))
            http.post("/v1/messages", json={"body": mode, "thread": s["thread"]},
                      headers=s["dev"])  # fmt: skip
            page.wait_for_selector(f"#x-total:text-is('{total + 1}')")  # updated, at once
            page.wait_for_timeout(200)
            assert _motion(page) == set(), (mode, _motion(page))
            assert page.locator("#x-graph .ring").count() == 0
            assert problems == []
            page.close()


def test_motion_bookkeeping_is_bounded_and_switches_are_not_arrivals(browser, tmp_path):
    """Ended motion is swept, and a group switch or another window
    doesn't make every node "arrive"."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        other = _join(http, "solo", group="other")
        http.post("/v1/messages", headers=other, json={"body": "x", "to": "*", "queue": True})
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        for i in range(5):
            http.post("/v1/messages", json={"body": f"m{i}", "thread": s["thread"]},
                      headers=s["dev"])  # fmt: skip
        page.wait_for_selector("#x-total:text-is('7')")
        page.wait_for_timeout(2200)  # everything started so far has ended
        http.post("/v1/messages", json={"body": "last", "thread": s["thread"]}, headers=s["dev"])
        page.wait_for_selector("#x-total:text-is('8')")
        keys = page.evaluate("() => [...moving.keys()]")
        ticks = [k for k in keys if k.startswith("tick:")]
        assert len(ticks) == 1, keys  # the last message's; the earlier ones were swept
        page.evaluate(WATCH_MOTION)
        page.click('.x-win[data-win="7d"]')  # another window: no arrivals
        page.wait_for_function("() => ex.win === '7d' && ex.data && !ex.loading")
        page.select_option("#group-select", "other")  # another group: no arrivals
        page.wait_for_selector('#x-graph .node[data-agent="solo"]')
        page.wait_for_timeout(200)
        assert not any(k.endswith(":arrive") for k in _motion(page)), _motion(page)
        assert problems == []
        page.close()


# motion edge cases


def _hide(page) -> None:
    page.evaluate("""() => { Object.defineProperty(document, 'hidden',
      { configurable: true, get: () => true });
      Object.defineProperty(document, 'visibilityState',
        { configurable: true, get: () => 'hidden' });
      document.dispatchEvent(new Event('visibilitychange')); }""")


def test_a_tween_never_outlives_its_snapshot_or_calm(browser, tmp_path):
    """A count tween in flight is dropped by a group switch, and by the page going hidden; the
    count shown is always the authoritative one."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        solo = _join(http, "solo", group="other")
        _join(http, "pal", group="other")
        http.post("/v1/messages", headers=solo, json={"body": "x", "to": "pal"})
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        # mid-tween group switch
        http.post("/v1/messages", json={"body": "t", "thread": s["thread"]}, headers=s["dev"])
        page.wait_for_function("() => ex.tweens.size > 0 || ex.data.total === 3")
        page.select_option("#group-select", "other")
        page.wait_for_function("() => ex.data && ex.data.group === 'other' && !ex.loading")
        page.wait_for_timeout(600)  # longer than a tween
        assert page.inner_text("#x-total") == "1"
        # mid-tween hidden, then another message: it lands on the real count at once
        page.select_option("#group-select", "project")
        page.wait_for_function("() => ex.data && ex.data.group === 'project' && !ex.loading")
        page.wait_for_selector("#x-total:text-is('3')")
        http.post("/v1/messages", json={"body": "u", "thread": s["thread"]}, headers=s["dev"])
        page.wait_for_function("() => ex.data.total === 4")
        _hide(page)
        http.post("/v1/messages", json={"body": "v", "thread": s["thread"]}, headers=s["dev"])
        page.wait_for_function("() => ex.data.total === 5")
        assert page.inner_text("#x-total") == "5"
        page.wait_for_timeout(600)
        assert page.inner_text("#x-total") == "5"
        assert problems == []
        page.close()


def test_a_count_that_returns_to_where_it_shows_stops_tweening(browser, tmp_path):
    """Within one snapshot: 1 open -> 0 open starts a tween; back to 1 open 10 ms later must
    cancel it, not leave 0 on screen."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.wait_for_selector("#x-open-threads:text-is('1 open')")
        page.evaluate(f"""async () => {{
          ex.openThreads.delete('{s["thread"]}'); renderTiles();
          await new Promise((r) => setTimeout(r, 10));
          ex.openThreads.add('{s["thread"]}'); renderTiles(); }}""")
        page.wait_for_timeout(600)
        assert page.inner_text("#x-open-threads") == "1 open"
        assert problems == []
        page.close()


def test_going_hidden_stops_what_is_running(browser, tmp_path):
    """Motion already running when the page is hidden stops: the listening breath included."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.evaluate("() => nodeEl('rev').classList.add('listening')")
        http.post("/v1/messages", json={"body": "go", "thread": s["thread"]}, headers=s["dev"])
        running = (
            "() => document.getAnimations().filter((a) => a.playState === 'running'"
            " && a.effect?.target?.closest?.('#explore')).length"
        )
        page.wait_for_function(f"{running} > 0")
        _hide(page)
        assert page.evaluate(running) == 0
        assert page.locator("#explore .ring").count() == 0
        assert page.evaluate("() => moving.size") == 0
        assert problems == []
        page.close()


def test_an_unchanged_redraw_or_unrelated_frame_does_not_regrow_the_spark(browser, tmp_path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.wait_for_timeout(500)
        page.evaluate("() => { moving.clear(); renderTiles(); renderTiles(); }")
        assert not [k for k in page.evaluate("() => [...moving.keys()]") if k.startswith("spark:")]
        page.evaluate(WATCH_MOTION)
        got = http.get("/v1/inbox", headers=s["rev"]).json()  # delivery frames only
        http.post(f"/v1/deliveries/{got['delivery_id']}/ack", headers=s["rev"])
        page.wait_for_selector("#x-unread-total:text-is('1')")
        assert not any(k.endswith(":grow") for k in _motion(page)), _motion(page)
        assert problems == []
        page.close()


def test_a_page_that_starts_hidden_runs_no_motion(browser, tmp_path):
    """Hidden before the app starts, with a really listening agent in the
    snapshot: the breath doesn't run."""
    import threading

    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        s = _seed(http)
        got = http.get("/v1/inbox", headers=s["rev"]).json()
        http.post(f"/v1/deliveries/{got['delivery_id']}/ack", headers=s["rev"])
        waiter = threading.Thread(target=lambda: httpx.get(
            hub.url + "/v1/inbox", params={"wait": "true", "timeout_s": 20},
            headers=s["rev"], timeout=30), daemon=True)  # fmt: skip
        waiter.start()
        page = browser.new_page()
        page.add_init_script("""Object.defineProperty(document, 'hidden',
          { configurable: true, get: () => true });
          Object.defineProperty(document, 'visibilityState',
          { configurable: true, get: () => 'hidden' });""")
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.wait_for_selector('#x-graph .node.listening[data-agent="rev"]', state="attached")
        assert page.evaluate("() => document.documentElement.classList.contains('motion-off')")
        running = (
            "() => document.getAnimations().filter((a) => a.playState === 'running'"
            " && a.effect?.target?.closest?.('#explore')).length"
        )
        assert page.evaluate(running) == 0
        assert problems == []
        page.close()
        http.post("/v1/messages", json={"body": "wake", "to": "rev"}, headers=s["dev"])
        waiter.join(timeout=30)
