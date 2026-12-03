"""Thread titles in the review UI (rename, close/reopen, new-thread title, search)."""

from pathlib import Path

import httpx

from agentbus.proof import compute_proof
from tests.hubproc import running_hub

ADMIN = {"Authorization": "Bearer t"}


def test_thread_titles_in_ui(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url)

        def join(name: str, secret: str) -> dict:
            proof = compute_proof(secret, "project", name)
            r = http.post("/v1/join", json={"group": "project", "name": name, "proof": proof})
            return {"Authorization": "Bearer " + r.json()["session_token"]}

        dev = join("developer", "s-dev-0123456789abcdefghijklmnopqrstu")
        join("reviewer", "s-rev-0123456789abcdefghijklmnopqrstu")
        t = http.post(
            "/v1/messages", json={"body": "hi", "to": "reviewer", "title": "Wake-ups"}, headers=dev
        ).json()["thread"]

        page = browser.new_page()
        problems: list[str] = []
        page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.on("dialog", lambda d: d.accept())  # the close confirmation

        page.goto(hub.url + "/")
        page.fill("#token-input", "t")
        page.click("#login-form button")
        page.wait_for_selector("#group-select option[value=project]", state="attached")
        page.select_option("#group-select", "project")
        page.wait_for_selector(f'li[data-thread="{t}"] .t-title:text-is("Wake-ups")')
        page.click(f'li[data-thread="{t}"]')
        page.wait_for_selector("#thread-title:text-is('Wake-ups')")

        # rename from the header; the list follows
        page.click("#rename-btn")
        assert page.input_value("#rename-input") == "Wake-ups"
        page.fill("#rename-input", "Push wake-ups <b>design</b>")
        page.click("#rename-form button[type=submit]")
        page.wait_for_selector("#thread-title:text-is('Push wake-ups <b>design</b>')")
        assert page.is_hidden("#rename-form")
        page.wait_for_selector(
            f'li[data-thread="{t}"] .t-title:text-is("Push wake-ups <b>design</b>")'
        )
        assert page.locator("#thread-title b").count() == 0
        got = http.get(f"/v1/admin/export/thread/{t}", params={"format": "json"}, headers=ADMIN)
        assert got.json()["thread"]["title"] == "Push wake-ups <b>design</b>"

        # an agent's rename arrives live
        http.patch(f"/v1/threads/{t}", json={"title": "Renamed by agent"}, headers=dev)
        page.wait_for_selector("#thread-title:text-is('Renamed by agent')", timeout=5000)

        # close and reopen
        page.click("#status-btn")
        page.wait_for_selector("#thread-status:text-is('closed')")
        assert page.inner_text("#status-btn") == "Reopen"
        r = http.post("/v1/messages", json={"body": "late", "thread": t}, headers=dev)
        assert r.status_code == 409
        page.click("#status-btn")
        page.wait_for_selector("#thread-status:text-is('open')")

        # a new thread with a title
        page.click("#new-thread-btn")
        page.fill("#nt-to", "reviewer")
        page.fill("#nt-title", "Hub container")
        page.fill("#nt-body", "please look at the Containerfile")
        page.click("#new-thread-form button[type=submit]")
        page.wait_for_selector("#thread-title:text-is('Hub container')")

        # search finds threads by title
        page.fill("#search-input", "agent")
        page.press("#search-input", "Enter")
        page.wait_for_selector(".search-results li.thread-hit")
        assert page.inner_text(".search-results li.thread-hit .t-title") == "Renamed by agent"
        page.click(".search-results li.thread-hit")
        page.wait_for_selector("#thread-title:text-is('Renamed by agent')")

        assert problems == []


def test_stale_rename_response_does_not_revert_a_newer_edit(browser, tmp_path: Path):
    """The UI's PATCH lands, an agent renames after it, and only then does
    the UI's (now stale) response arrive. The newer title must stay."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url)
        proof = compute_proof("s-dev-0123456789abcdefghijklmnopqrstu", "project", "developer")
        r = http.post("/v1/join", json={"group": "project", "name": "developer", "proof": proof})
        dev = {"Authorization": "Bearer " + r.json()["session_token"]}
        proof = compute_proof("s-rev-0123456789abcdefghijklmnopqrstu", "project", "reviewer")
        http.post("/v1/join", json={"group": "project", "name": "reviewer", "proof": proof})
        t = http.post(
            "/v1/messages", json={"body": "hi", "to": "reviewer", "title": "Original"}, headers=dev
        ).json()["thread"]

        page = browser.new_page()
        page.goto(hub.url + "/")
        page.fill("#token-input", "t")
        page.click("#login-form button")
        page.wait_for_selector("#group-select option[value=project]", state="attached")
        page.select_option("#group-select", "project")
        page.click(f'li[data-thread="{t}"]')
        page.wait_for_selector("#thread-title:text-is('Original')")
        page.wait_for_selector("#live.on")

        held = []

        def hold_response(route):
            held.append((route, route.fetch()))  # reaches the hub now; response held back

        page.route(f"**/v1/admin/threads/{t}", hold_response)
        page.click("#rename-btn")
        page.fill("#rename-input", "From the UI")
        page.click("#rename-form button[type=submit]")
        page.wait_for_selector("#thread-title:text-is('From the UI')")  # via the stream
        http.patch(f"/v1/threads/{t}", json={"title": "Agent, later"}, headers=dev)
        page.wait_for_selector("#thread-title:text-is('Agent, later')")
        route, response = held[0]
        route.fulfill(response=response)  # the stale response lands now
        page.wait_for_timeout(300)
        assert page.inner_text("#thread-title") == "Agent, later"
        assert page.inner_text(f'li[data-thread="{t}"] .t-title') == "Agent, later"
