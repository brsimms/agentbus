"""The Manage page in a real browser against a real hub.
Every removal is preview -> confirm; cancel changes nothing; deletes are gated."""

import json
from pathlib import Path

import httpx

from agentbus.proof import compute_proof
from tests.hubproc import running_hub

ADMIN = {"Authorization": "Bearer t"}


def _join(http: httpx.Client, group: str, name: str) -> dict:
    secret = f"s-{name}-0123456789abcdefghijklmnopqrstuvwxyz"
    r = http.post("/v1/join", json={"group": group, "name": name,
                                    "proof": compute_proof(secret, group, name)})  # fmt: skip
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["session_token"]}


def _thread(http: httpx.Client, who: dict, to: str, title: str, *, close: bool) -> str:
    t = http.post("/v1/messages", json={"body": "hi", "to": to, "title": title},
                  headers=who).json()["thread"]  # fmt: skip
    if close:
        http.patch(f"/v1/threads/{t}", json={"status": "closed"}, headers=who)
    return t


def _exists(http: httpx.Client, thread: str) -> bool:
    r = http.get("/v1/admin/history", params={"thread": thread}, headers=ADMIN)
    return r.status_code == 200


def _open_manage(page, url: str, problems: list[str]) -> None:
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.on("dialog", lambda d: (problems.append("dialog: " + d.message), d.dismiss()))
    page.goto(url + "/")
    page.fill("#token-input", "t")
    page.click("#login-form button")
    page.wait_for_selector("#group-select option[value=project]", state="attached")
    page.click("#tab-manage")
    page.wait_for_selector("#m-group-table tr[data-group=project]")


def _list_threads(page, status: str) -> None:
    page.select_option("#m-thread-group", "project")
    page.select_option("#m-thread-status", status)
    page.click("#m-thread-filter button[type=submit]")


def test_manage_archive_cancel_and_gated_delete(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        dev = _join(http, "project", "dev")
        _join(http, "project", "rev")
        done = _thread(http, dev, "rev", "Old and done", close=True)
        keep = _thread(http, dev, "rev", "Keep me", close=True)
        live = _thread(http, dev, "rev", "Still open", close=False)

        page = browser.new_page()
        problems: list[str] = []
        _open_manage(page, hub.url, problems)
        assert "No archives yet." in page.inner_text("#m-archives")
        row = page.inner_text("#m-group-table tr[data-group=project]")
        assert "2/2" in row and "1/2" in row  # agents active/all, threads open/closed

        # cancel changes nothing
        _list_threads(page, "closed")
        page.check(f'#m-thread-table input[data-thread="{keep}"]')
        page.click("#m-delete-btn")
        page.wait_for_selector("#m-confirm >> text=Keep me")
        page.click("#m-confirm button:text-is('Cancel')")
        assert page.locator("#m-confirm").is_hidden() and _exists(http, keep)
        page.uncheck(f'#m-thread-table input[data-thread="{keep}"]')

        # preview, then confirm, archives the thread; the archives list shows it
        page.check(f'#m-thread-table input[data-thread="{done}"]')
        page.click("#m-archive-btn")
        page.wait_for_selector("#m-confirm >> text=Old and done")
        assert "written to the hub's archive directory first" in page.inner_text("#m-confirm")
        page.click("#m-confirm button:text-is('Confirm')")
        page.wait_for_selector("#m-result")
        assert str(tmp_path / "archive") in page.inner_text("#m-result")
        assert not _exists(http, done) and _exists(http, keep)
        page.wait_for_selector("#m-archive-table >> text=1 thread(s)")
        page.click("#m-confirm button:text-is('Done')")

        # deleting an open thread is gated: skipped unless included, then the word must be typed
        _list_threads(page, "open")
        page.check(f'#m-thread-table input[data-thread="{live}"]')
        page.click("#m-delete-btn")
        page.wait_for_selector("#m-confirm >> text=Nothing to remove.")
        assert "Include open threads" in page.inner_text("#m-confirm")
        page.click("#m-confirm button:text-is('Cancel')")
        page.check("#m-include-open")
        page.click("#m-delete-btn")
        page.wait_for_selector("#m-confirm >> text=Still open")
        confirm = page.locator("#m-confirm button:text-is('Confirm')")
        assert "can't be undone" in page.inner_text("#m-confirm") and confirm.is_disabled()
        page.fill('#m-confirm input[aria-label="Type to confirm"]', "delet")
        assert confirm.is_disabled()
        page.fill('#m-confirm input[aria-label="Type to confirm"]', "delete")
        confirm.click()
        page.wait_for_selector("#m-result >> text=Nothing was written to disk")
        assert not _exists(http, live)
        assert problems == []
        page.close()


def test_manage_group_delete_is_gated_while_in_use(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        _join(http, "project", "dev")
        doomed = _join(http, "doomed", "worker")

        page = browser.new_page()
        problems: list[str] = []
        _open_manage(page, hub.url, problems)
        delete = '#m-group-table tr[data-group=doomed] [data-action="delete-group"]'
        sent: list[str] = []
        page.on("request", lambda r: sent.append(r.url) if "dry_run=false" in r.url else None)
        page.click(delete)
        page.wait_for_selector("#m-confirm >> text=In use: active agents worker")
        assert "Confirming now deletes it anyway" in page.inner_text("#m-confirm")
        assert page.locator("#m-confirm input[type=checkbox][aria-label=Force]").count() == 0
        confirm = page.locator("#m-confirm button:text-is('Confirm')")
        assert confirm.is_disabled()
        # in use: typing the name is the deliberate step, and it's sent as a force
        page.fill('#m-confirm input[aria-label="Type to confirm"]', "doomed")
        assert confirm.is_enabled()
        page.click("#m-confirm button:text-is('Cancel')")
        assert sent == []

        http.post("/v1/sessions/end", headers=doomed)  # the agent leaves
        page.click(delete)
        page.wait_for_selector("#m-confirm >> text=Type the group name")
        assert "In use" not in page.inner_text("#m-confirm")
        assert confirm.is_disabled()
        page.fill('#m-confirm input[aria-label="Type to confirm"]', "doomed")
        confirm.click()
        page.wait_for_selector("#m-result >> text=Archived")
        assert len(sent) == 1 and "force" not in sent[0]  # not in use: no force
        page.wait_for_selector("#m-group-table tr[data-group=doomed]", state="detached")
        groups = [g["name"] for g in http.get("/v1/admin/groups", headers=ADMIN).json()]
        assert "doomed" not in groups and "project" in groups
        assert "doomed" not in page.inner_text("#group-select")
        assert problems == []
        page.close()


def test_manage_retry_is_a_re_preview_prompt(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        dev = _join(http, "project", "dev")
        _join(http, "project", "rev")
        t = _thread(http, dev, "rev", "Racing", close=True)

        page = browser.new_page()
        problems: list[str] = []
        _open_manage(page, hub.url, problems)

        def answer_retry(route):  # the hub saw a change between its two phases
            body = json.loads(route.request.post_data or "{}")
            if body.get("dry_run"):
                route.continue_()
                return
            route.fulfill(status=200, content_type="application/json", body=json.dumps({
                "status": "retry", "dry_run": False, "dump": True, "counts": {"threads": 1},
                "scope": {"threads": [t]}, "threads": [],
            }))  # fmt: skip

        page.route("**/v1/admin/archive", answer_retry)
        _list_threads(page, "closed")
        page.check(f'#m-thread-table input[data-thread="{t}"]')
        page.click("#m-archive-btn")
        page.wait_for_selector("#m-confirm >> text=Racing")
        page.click("#m-confirm button:text-is('Confirm')")
        page.wait_for_selector("#m-retry")
        assert "Preview again" in page.inner_text("#m-confirm")
        assert _exists(http, t)
        page.unroute("**/v1/admin/archive")
        page.click("#m-confirm button:text-is('Preview again')")
        page.wait_for_selector("#m-confirm >> text=Racing")
        page.click("#m-confirm button:text-is('Confirm')")
        page.wait_for_selector("#m-result >> text=Archived")
        assert not _exists(http, t)
        assert problems == []
        page.close()


def test_the_open_group_deleted_elsewhere_moves_the_page_off_it(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        _join(http, "project", "dev")
        _join(http, "doomed", "worker")
        page = browser.new_page()
        problems: list[str] = []
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.goto(hub.url + "/")
        page.fill("#token-input", "t")
        page.click("#login-form button")
        page.wait_for_selector("#group-select option[value=doomed]", state="attached")
        page.select_option("#group-select", "doomed")
        page.wait_for_function("() => document.querySelector('#live').textContent === 'live'")
        r = http.delete("/v1/admin/groups/doomed", params={"force": True}, headers=ADMIN)
        assert r.status_code == 200, r.text
        page.wait_for_selector("#toast >> text=Group doomed was deleted")
        page.wait_for_function(
            "() => document.querySelector('#group-select').value !== 'doomed'"
            " && document.querySelector('#live').textContent === 'live'"
        )
        assert "doomed" not in page.inner_text("#group-select")
        assert problems == []
        page.close()


def test_manage_deletes_orphan_blobs_after_a_typed_confirm(browser, tmp_path: Path):
    import time

    with running_hub(tmp_path, BLOB_ORPHAN_GRACE_S="1") as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        dev = _join(http, "project", "dev")
        r = http.post("/v1/blobs", content=b"left behind",
                      headers=dev | {"Content-Type": "text/plain"})  # fmt: skip
        blob = r.json()["blob_id"]
        time.sleep(1.2)  # past the grace period
        page = browser.new_page()
        problems: list[str] = []
        _open_manage(page, hub.url, problems)
        page.wait_for_selector("#m-orphans >> text=1 orphan blob(s)")
        page.click("#m-orphans-btn")
        page.wait_for_selector("#m-confirm >> text=project: 1 blob(s)")
        confirm = page.locator("#m-confirm button:text-is('Confirm')")
        assert confirm.is_disabled()
        page.fill('#m-confirm input[aria-label="Type to confirm"]', "delete")
        confirm.click()
        page.wait_for_selector("#m-result >> text=Nothing was written to disk")
        page.wait_for_selector("#m-orphans >> text=No orphan blobs.")
        meta = http.get(f"/v1/admin/blobs/{blob}/meta", headers=ADMIN)
        assert meta.status_code == 404
        assert problems == []
        page.close()


# races and partial failures


def test_confirm_sends_once_even_if_inputs_change_while_it_runs(browser, tmp_path: Path):
    """Editing the typed field during the request must not re-enable Confirm."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        dev = _join(http, "project", "dev")
        _join(http, "project", "rev")
        t = _thread(http, dev, "rev", "Once only", close=True)
        page = browser.new_page()
        problems: list[str] = []
        _open_manage(page, hub.url, problems)
        held, sent = [], []

        def hold(route):
            body = json.loads(route.request.post_data or "{}")
            if body.get("dry_run"):
                route.continue_()
            else:
                sent.append(body)
                held.append(route)

        page.route("**/v1/admin/archive", hold)
        _list_threads(page, "closed")
        page.check(f'#m-thread-table input[data-thread="{t}"]')
        page.click("#m-delete-btn")
        page.wait_for_selector("#m-confirm >> text=Once only")
        typed = page.locator('#m-confirm input[aria-label="Type to confirm"]')
        typed.fill("delete")
        confirm = page.locator("#m-confirm button:text-is('Confirm')")
        confirm.click()
        page.wait_for_function("() => true")  # let the request start
        assert typed.is_disabled() and confirm.is_disabled()
        page.evaluate("""() => { const i = document.querySelector('#m-confirm input');
            i.disabled = false; i.value = 'delete'; i.dispatchEvent(new Event('input')); }""")
        assert confirm.is_disabled()  # still one request in flight
        confirm.click(force=True)
        assert len(sent) == 1
        held[0].continue_()
        page.wait_for_selector("#m-result >> text=Nothing was written to disk")
        assert len(sent) == 1 and not _exists(http, t)
        assert problems == []
        page.close()


NO_DUMP = '#m-confirm input[aria-label="Don\'t archive"]'


def test_dont_archive_redraws_the_preview_as_a_delete(browser, tmp_path: Path):
    """The preview shows exactly what Confirm will send; the
    toggle redraws it in place, keeping what was typed."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        _join(http, "project", "dev")
        w = _join(http, "spare", "worker")
        http.post("/v1/sessions/end", headers=w)
        page = browser.new_page()
        problems: list[str] = []
        _open_manage(page, hub.url, problems)
        seen: list[str] = []
        page.on("request", lambda r: seen.append(r.url) if "/groups/spare" in r.url else None)
        page.click('#m-group-table tr[data-group=spare] [data-action="delete-group"]')
        page.wait_for_selector("#m-confirm >> text=written to the hub's archive directory first")
        typed = '#m-confirm input[aria-label="Type to confirm"]'
        page.fill(typed, "spare")  # typed first: toggling keeps it
        page.check(NO_DUMP)
        page.wait_for_selector("#m-confirm >> text=can't be undone")
        text = page.inner_text("#m-confirm")
        assert "Deletes:" in text and "archive directory first" not in text
        assert page.is_checked(NO_DUMP) and page.input_value(typed) == "spare"
        page.uncheck(NO_DUMP)  # and back: the wording follows, the typed name stays
        page.wait_for_selector("#m-confirm >> text=archive directory first")
        page.check(NO_DUMP)
        page.wait_for_selector("#m-confirm >> text=can't be undone")
        assert page.input_value(typed) == "spare"
        assert len([u for u in seen if "dry_run=true" in u]) == 1  # redrawn, not previewed again
        page.click("#m-confirm button:text-is('Confirm')")
        page.wait_for_selector("#m-result >> text=Nothing was written to disk")
        assert any("dry_run=false" in u and "dump=false" in u for u in seen)  # what was sent
        assert not (tmp_path / "archive").exists()
        assert problems == []
        page.close()


def test_a_stale_thread_list_never_replaces_a_newer_one(browser, tmp_path: Path):
    """Filter answers that arrive out of order."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        dev = _join(http, "project", "dev")
        _join(http, "project", "rev")
        _thread(http, dev, "rev", "Closed one", close=True)
        _thread(http, dev, "rev", "Open one", close=False)
        page = browser.new_page()
        problems: list[str] = []
        _open_manage(page, hub.url, problems)
        held = []

        def hold_closed(route):
            if "status=closed" in route.request.url:
                held.append(route)
            else:
                route.continue_()

        page.route("**/v1/admin/threads?*", hold_closed)
        _list_threads(page, "closed")  # held
        page.wait_for_function("() => true")
        _list_threads(page, "open")  # answered first
        page.wait_for_selector("#m-thread-table >> text=Open one")
        assert held
        for r in held:
            r.continue_()
        page.wait_for_timeout(300)
        text = page.inner_text("#m-threads")
        assert "Open one" in text and "Closed one" not in text
        assert problems == []
        page.close()


def test_manage_reports_files_it_could_not_remove(browser, tmp_path: Path):
    """A partial failure is shown, not reported as a clean delete."""
    import os
    import time

    with running_hub(tmp_path, BLOB_ORPHAN_GRACE_S="1") as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        _join(http, "project", "dev")
        stuck = tmp_path / "blobs" / "g_gone"
        stuck.mkdir(parents=True)
        (stuck / "b_stuck").write_bytes(b"stuck")
        old = time.time() - 60
        os.utime(stuck / "b_stuck", (old, old))
        stuck.chmod(0o500)  # its directory can't be written: the unlink fails
        try:
            page = browser.new_page()
            problems: list[str] = []
            _open_manage(page, hub.url, problems)
            page.wait_for_selector("#m-orphans >> text=1 stray file(s)")
            page.click("#m-orphans-btn")
            page.wait_for_selector("#m-confirm >> text=1 stray file(s) with no blob")
            page.fill('#m-confirm input[aria-label="Type to confirm"]', "delete")
            page.click("#m-confirm button:text-is('Confirm')")
            page.wait_for_selector("#m-unlink-failed")
            assert "g_gone/b_stuck" in page.inner_text("#m-unlink-failed")
            assert (stuck / "b_stuck").exists()
            assert problems == []
            page.close()
        finally:
            stuck.chmod(0o700)


def test_a_group_in_use_is_deleted_once_its_name_is_typed(browser, tmp_path: Path):
    """No separate force checkbox; the typed name confirms, and the request forces."""
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)
        _join(http, "project", "dev")
        _join(http, "busy", "worker")  # active: the group is in use
        page = browser.new_page()
        problems: list[str] = []
        _open_manage(page, hub.url, problems)
        sent: list[str] = []
        page.on("request", lambda r: sent.append(r.url) if "dry_run=false" in r.url else None)
        page.click('#m-group-table tr[data-group=busy] [data-action="delete-group"]')
        page.wait_for_selector("#m-confirm >> text=In use: active agents worker")
        page.fill('#m-confirm input[aria-label="Type to confirm"]', "busy")
        page.click("#m-confirm button:text-is('Confirm')")
        page.wait_for_selector("#m-result >> text=Archived")
        assert len(sent) == 1 and "force=true" in sent[0]
        groups = [g["name"] for g in http.get("/v1/admin/groups", headers=ADMIN).json()]
        assert "busy" not in groups
        assert problems == []
        page.close()
