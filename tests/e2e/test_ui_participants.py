"""Agent management on Manage, and the Threads page's
Participants pane, in a real browser against a real hub."""

from pathlib import Path

import httpx

from agentbus.proof import compute_proof
from tests.hubproc import running_hub


def _join(http: httpx.Client, name: str, group: str = "project") -> dict:
    secret = f"s-{name}-0123456789abcdefghijklmnopqrstuvwxyz"
    r = http.post("/v1/join", json={"group": group, "name": name,
                                    "proof": compute_proof(secret, group, name)})  # fmt: skip
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["session_token"]}


def _open(page, url: str, problems: list[str]) -> None:
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.goto(url + "/")
    page.fill("#token-input", "t")
    page.click("#login-form button")
    page.wait_for_selector("#group-select option[value=project]", state="attached")
    page.select_option("#group-select", "project")
    page.click("#tab-threads")


def _stat(page, name: str, stat: str) -> str:
    return page.locator(f'#people-list li[data-person="{name}"] [data-stat="{stat}"]').inner_text()


def test_manage_lists_agents_and_retire_goes_through_the_confirm_box(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        _join(http, "dev")
        _join(http, "rev")
        _join(http, "other", group="elsewhere")
        page = browser.new_page()
        problems: list[str] = []
        dialogs: list[str] = []
        page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
        _open(page, hub.url, problems)
        page.wait_for_selector('#people-list li[data-agent="rev"]')
        # the Threads pane: read-only, with a way to Manage
        assert page.locator(".agents-pane button[data-action]").count() == 0
        assert page.inner_text("#people-hint").startswith("No thread open")
        page.click("#manage-agents-link")
        page.wait_for_selector("#m-agent-table")
        groups = page.eval_on_selector_all("#m-agent-table tr[data-agent]",
                                           "(els) => els.map((e) => e.dataset.group)")  # fmt: skip
        assert sorted(set(groups)) == ["elsewhere", "project"]  # hub-wide
        row = page.locator('#m-agent-table tr[data-group="project"][data-agent="rev"]')
        # read-only toggles directly
        row.locator("button[data-action=read-only]").click()
        page.wait_for_function("() => document.querySelector("
                               "'#m-agent-table tr[data-agent=\"rev\"]').innerText"
                               ".includes('read-only')")  # fmt: skip
        # retire: the confirm box, Cancel first, then Confirm
        row.locator("button[data-action=retire]").click()
        page.wait_for_selector("#m-confirm:not([hidden]) :text('Retire rev')")
        assert "the name is free" in page.inner_text("#m-confirm")
        page.click("#m-confirm button:text('Cancel')")
        assert page.locator("#m-confirm").is_hidden()
        assert page.locator('#m-agent-table tr[data-agent="rev"]').count() == 1
        row.locator("button[data-action=retire]").click()
        page.click("#m-agent-confirm")
        page.wait_for_selector('#m-agent-table tr[data-agent="rev"]', state="detached")
        assert page.locator("#m-confirm").is_hidden()
        assert dialogs == []  # never window.confirm
        # the Threads pane followed (the identity frame)
        page.click("#tab-threads")
        page.wait_for_selector('#people-list li[data-agent="rev"]', state="detached")
        assert problems == []
        page.close()


def test_the_participants_pane_follows_the_open_thread(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        dev, rev, third = _join(http, "dev"), _join(http, "rev"), _join(http, "third")
        t = http.post(
            "/v1/messages",
            headers=dev,
            json={"body": "please review", "to": "rev", "title": "Parser fix"},
        ).json()["thread"]
        http.post("/v1/messages", json={"body": "on it", "thread": t}, headers=rev)
        # third joins, says something, and leaves: a former participant
        assert http.post(f"/v1/threads/{t}/participants", headers=third).status_code == 200
        http.post("/v1/messages", json={"body": "drive-by", "thread": t}, headers=third)
        assert http.delete(f"/v1/threads/{t}/participants/me", headers=third).status_code == 200
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.click(f'li[data-thread="{t}"]')
        page.wait_for_selector('#people-list li[data-person="third"]')
        names = page.eval_on_selector_all("#people-list li[data-person]",
                                          "(els) => els.map((e) => e.dataset.person)")  # fmt: skip
        assert names == ["dev", "rev", "third"]  # current first, the former one last
        former = page.locator('#people-list li[data-person="third"]')
        assert "left" in former.inner_text() and "former" in former.get_attribute("class")
        assert former.locator('[data-stat="unread"]').count() == 0
        assert (_stat(page, "dev", "sent"), _stat(page, "rev", "sent")) == ("sent 1", "sent 1")
        # each has the other two's messages unread (third's drive-by included)
        assert (_stat(page, "dev", "unread"), _stat(page, "rev", "unread")) == (
            "unread 2", "unread 2")  # fmt: skip
        assert page.locator(".agents-pane button[data-action]").count() == 0
        # a posted message: the sender's sent goes up, the other current agent's unread too
        http.post("/v1/messages", json={"body": "fixed", "thread": t}, headers=dev)
        page.wait_for_function("() => document.querySelector('#people-list li[data-person=\"dev\"]"
                               " [data-stat=\"sent\"]').textContent === 'sent 2'")  # fmt: skip
        assert _stat(page, "rev", "unread") == "unread 3"
        assert _stat(page, "dev", "unread") == "unread 2"  # not its own
        # an ack: the delivery frame refetches, and rev's unread drops
        got = http.get("/v1/inbox", headers=rev).json()
        http.post(f"/v1/deliveries/{got['delivery_id']}/ack", headers=rev)
        page.wait_for_function("() => document.querySelector('#people-list li[data-person=\"rev\"]"
                               " [data-stat=\"unread\"]').textContent === 'unread 0'")  # fmt: skip
        # third joins again while the thread is open: the thread frame's participants changed,
        # so the pane asks the hub, and third is current again
        assert http.post(f"/v1/threads/{t}/participants", headers=third).status_code == 200
        page.wait_for_function("() => !document.querySelector('#people-list li[data-person="
                               "\"third\"]').classList.contains('former')")  # fmt: skip
        # a name filters the list to that agent's threads
        page.click('#people-list li[data-person="rev"] .agent-name button.link')
        page.wait_for_function("() => state.threadFilter.agents.join() === 'rev'")
        assert page.locator("#thread-chips .chip").first.inner_text().startswith("with: rev")
        # closing the thread: back to the group's agents
        page.evaluate("() => closeThread()")
        page.wait_for_selector('#people-list li[data-agent="dev"]')
        assert problems == []
        page.close()


def test_a_message_racing_the_participants_request_counts_once(browser, tmp_path):
    """The response's `seq` says which messages it counts. A message frame that arrives while
    the request is out, ahead of its thread frame, is added on top of an answer that predates
    it; one the answer already counts isn't counted twice."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        dev = _join(http, "dev")
        _join(http, "rev")
        t = http.post("/v1/messages", headers=dev, json={"body": "one", "to": "rev"})
        t = t.json()["thread"]
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.wait_for_selector(f'li[data-thread="{t}"]')
        admin = {"Authorization": "Bearer t"}
        held = []
        page.route("**/participants", lambda route: held.append(route))
        page.click(f'li[data-thread="{t}"]')
        while not held:
            page.wait_for_timeout(50)
        # Past the answer: a message frame alone (its thread frame not here yet), which the
        # answer can't count and nothing else will ask the hub about.
        before = http.get(f"/v1/admin/threads/{t}/participants", headers=admin).json()
        page.evaluate("""([t, seq]) => applyFrame({ event: 'message', payload: {
          id: 'm_raced', seq, thread: t, group: 'project', from: 'dev', to: null, kind: null,
          body: 'raced', refs: [], created_at: new Date().toISOString() } })""",
                      [t, before["seq"] + 1])  # fmt: skip
        held[0].fulfill(json=before)
        page.wait_for_selector('#people-list li[data-person="dev"]')
        assert _stat(page, "dev", "sent") == "sent 2"  # 1 counted + the raced one
        assert _stat(page, "rev", "unread") == "unread 2"
        assert problems == []
        page.close()


def test_a_message_the_participants_answer_already_counts_is_not_added_again(browser, tmp_path):
    """A real message whose frames arrive while the first request is out, answered after it:
    the answer's `seq` covers it, so the replay skips it."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        dev = _join(http, "dev")
        _join(http, "rev")
        t = http.post("/v1/messages", headers=dev, json={"body": "one", "to": "rev"})
        t = t.json()["thread"]
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.wait_for_selector(f'li[data-thread="{t}"]')
        held = []
        page.route("**/participants", lambda route: held.append(route))
        page.click(f'li[data-thread="{t}"]')
        while not held:
            page.wait_for_timeout(50)
        http.post("/v1/messages", json={"body": "two", "thread": t}, headers=dev)
        page.wait_for_function(
            "() => state.thread.messages.length === 2"
            " && state.peopleRaced && state.peopleRaced.length === 1"
        )
        held[0].continue_()  # computed now: it counts "two"
        page.unroute("**/participants")
        page.wait_for_selector('#people-list li[data-person="dev"]')
        page.wait_for_timeout(300)
        assert len(held) == 1  # nothing asked again
        assert _stat(page, "dev", "sent") == "sent 2"
        assert _stat(page, "rev", "unread") == "unread 2"
        assert problems == []
        page.close()


# races


def test_an_ack_while_the_pane_loads_is_not_lost(browser, tmp_path):
    """An answer computed before an ack, delivered after its delivery frame: acks don't move the
    thread's rev, so the pane asks again rather than keep the older unread."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        dev, rev = _join(http, "dev"), _join(http, "rev")
        t = http.post("/v1/messages", headers=dev, json={"body": "one", "to": "rev"})
        t = t.json()["thread"]
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.wait_for_selector(f'li[data-thread="{t}"]')
        held = []
        page.route("**/participants", lambda route: held.append(route))
        page.click(f'li[data-thread="{t}"]')
        while not held:
            page.wait_for_timeout(50)
        before = http.get(f"/v1/admin/threads/{t}/participants",
                          headers={"Authorization": "Bearer t"}).json()  # fmt: skip
        assert before["participants"][1]["unread"] == 1
        page.evaluate("() => { window.__deliveries = 0; const real = window.applyThreadsFrame;"
                      " window.applyThreadsFrame = (f) => { if (f.event === 'delivery')"
                      " window.__deliveries++; return real(f); }; }")  # fmt: skip
        got = http.get("/v1/inbox", headers=rev).json()
        http.post(f"/v1/deliveries/{got['delivery_id']}/ack", headers=rev)
        page.wait_for_function("() => window.__deliveries >= 2")  # the lease, then the ack
        held[0].fulfill(json=before)  # the older answer lands last
        page.unroute("**/participants")  # before the refetch (250 ms later) goes out
        page.wait_for_function("() => document.querySelector('#people-list li[data-person=\"rev\"]"
                               " [data-stat=\"unread\"]')?.textContent === 'unread 0'")  # fmt: skip
        assert problems == []
        page.close()


def test_a_retired_names_successor_joining_the_open_thread_appears(browser, tmp_path):
    """The retired identity keeps its own (former) row; its successor joining live is a new,
    current one."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        admin = {"Authorization": "Bearer t"}
        dev, rev = _join(http, "dev"), _join(http, "rev")
        t = http.post("/v1/messages", headers=dev, json={"body": "one", "to": "rev"})
        t = t.json()["thread"]
        http.post("/v1/messages", json={"body": "two", "thread": t}, headers=rev)
        assert (
            http.post("/v1/admin/identities/project/rev/retire", headers=admin).status_code == 200
        )
        page = browser.new_page()
        problems: list[str] = []
        _open(page, hub.url, problems)
        page.click(f'li[data-thread="{t}"]')
        page.wait_for_selector('#people-list li[data-person="rev"].former')
        successor = _join(http, "rev")  # a new identity: the retired one freed the name
        page.wait_for_function("() => state.agents.some((a) => a.name === 'rev' && a.active)")
        page.wait_for_timeout(400)  # the identity-triggered refresh is done
        assert http.post(f"/v1/threads/{t}/participants", headers=successor).status_code == 200
        page.wait_for_function("() => document.querySelectorAll("
                               "'#people-list li[data-person=\"rev\"]').length === 2")  # fmt: skip
        rows = page.eval_on_selector_all('#people-list li[data-person="rev"]',
                                         "(els) => els.map((e) => e.className)")  # fmt: skip
        assert ["former" in c for c in rows] == [False, True]  # current first
        assert "rev" in page.inner_text("#thread-meta")
        assert problems == []
        page.close()
