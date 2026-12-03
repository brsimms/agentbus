"""The top bar's three zones. Page tabs, the group picker
(dimmed on hub-wide Manage), a read-only padlock, and one account menu holding Forget token."""

from pathlib import Path

import httpx

from agentbus.proof import compute_proof
from tests.hubproc import running_hub

ADMIN = {"Authorization": "Bearer t"}


def _join(http: httpx.Client, group: str, name: str) -> None:
    secret = f"s-{name}-0123456789abcdefghijklmnopqrstuvwxyz"
    r = http.post("/v1/join", json={"group": group, "name": name,
                                    "proof": compute_proof(secret, group, name)})  # fmt: skip
    assert r.status_code == 200, r.text


def _login(page, url: str) -> None:
    page.goto(url + "/")
    page.fill("#token-input", "t")
    page.click("#login-form button")
    page.wait_for_selector("#group-select option[value=project]", state="attached")


def test_tabs_picker_padlock_and_account_menu(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        _join(http, "project", "dev")
        page = browser.new_page()
        problems: list[str] = []
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.on("dialog", lambda d: (problems.append("dialog: " + d.message), d.dismiss()))
        _login(page, hub.url)
        page.select_option("#group-select", "project")

        # the old controls are gone; Threads is the default page; Explore is a tab
        for gone in ("#lock-btn", "#manage-btn", "#manage-close"):
            assert page.locator(gone).count() == 0
        assert page.get_attribute("#tab-threads", "aria-selected") == "true"
        assert page.locator("#tab-explore").is_visible()
        assert page.get_attribute("#tab-explore", "aria-selected") == "false"
        assert page.locator("#lock-badge").is_hidden()  # not locked

        # Manage: hub-wide, so the picker is dimmed (disabled) but stays in place
        box = page.locator("#group-select").bounding_box()
        page.click("#tab-manage")
        page.wait_for_selector("#m-group-table tr[data-group=project]")
        assert page.get_attribute("#tab-manage", "aria-selected") == "true"
        assert page.is_disabled("#group-select")
        assert "hub-wide" in page.get_attribute("#group-select", "title")
        assert page.locator("#group-select").bounding_box() == box  # no layout shift
        assert page.locator(".threads-pane").is_hidden()

        # lock is done in Manage; Threads then shows the read-only padlock
        lock = "#m-group-table tr[data-group=project] [data-action=lock-group]"
        page.click(lock)
        page.wait_for_selector(f"{lock}:text('Unlock')")
        groups = http.get("/v1/admin/groups", headers=ADMIN).json()
        assert next(g for g in groups if g["name"] == "project")["locked"] is True
        assert page.locator("#lock-badge").is_hidden()  # not on hub-wide Manage
        page.click("#tab-threads")
        assert page.is_enabled("#group-select")
        badge = page.locator("#lock-badge")
        assert badge.is_visible() and "Change in Manage" in badge.get_attribute("title")
        box = page.locator("#group-select").bounding_box()
        badge.click()  # the badge only takes you to Manage
        page.wait_for_selector("#tab-manage[aria-selected=true]")
        assert page.locator("#group-select").bounding_box() == box  # locked: still no shift
        assert not badge.is_visible()
        assert next(g for g in http.get("/v1/admin/groups", headers=ADMIN).json()
                    if g["name"] == "project")["locked"] is True  # fmt: skip

        # the chosen page survives a reload
        page.reload()
        page.wait_for_selector("#tab-manage[aria-selected=true]")
        assert page.locator("#manage").is_visible()

        # account menu: hub, version, Forget token; Escape and outside clicks close it
        page.click("#account-btn")
        assert page.get_attribute("#account-btn", "aria-expanded") == "true"
        assert page.inner_text("#account-hub") == hub.url
        version = http.get("/v1/health").json()["version"]
        page.wait_for_selector(f"#account-version:text('{version}')")
        page.keyboard.press("Escape")
        assert page.locator("#account-menu").is_hidden()
        page.click("#account-btn")
        page.click("#manage h2")
        assert page.locator("#account-menu").is_hidden()
        page.click("#account-btn")
        page.click("#logout-btn")
        page.wait_for_selector("#login:not([hidden])")
        assert page.evaluate("() => localStorage.getItem('agentbus.adminToken')") is None
        assert problems == []
        page.close()


def test_a_thread_link_opens_on_threads_whatever_page_was_last(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        _join(http, "project", "dev")
        secret = "s-rev-0123456789abcdefghijklmnopqrstuvwxyz"
        proof = compute_proof(secret, "project", "rev")
        rev = http.post("/v1/join", json={"group": "project", "name": "rev", "proof": proof})
        token = {"Authorization": "Bearer " + rev.json()["session_token"]}
        t = http.post("/v1/messages", json={"body": "hello", "to": "dev"}, headers=token)
        thread = t.json()["thread"]
        page = browser.new_page()
        _login(page, hub.url)
        page.click("#tab-manage")
        page.wait_for_selector("#m-group-table")
        page.goto(f"{hub.url}/ui/#project/{thread}")
        page.reload()
        page.wait_for_selector("#tab-threads[aria-selected=true]")
        page.wait_for_selector(".msg:has-text('hello')")
        # leaving Threads drops the thread from the link, so a reload keeps the page
        page.click("#tab-manage")
        page.wait_for_selector("#m-group-table")
        assert page.evaluate("() => location.hash") == "#project"
        page.reload()
        page.wait_for_selector("#tab-manage[aria-selected=true]")
        page.close()
