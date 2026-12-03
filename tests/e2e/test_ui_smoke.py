"""Smoke test: the review UI in a real browser against a real hub.

Uses the installed Google Chrome through Playwright (no browser download); skips if unavailable.
"""

from pathlib import Path

import httpx

from agentbus.proof import compute_proof
from tests.hubproc import running_hub


def test_review_ui(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url)

        def join(name: str, secret: str) -> dict:
            proof = compute_proof(secret, "project", name)
            r = http.post("/v1/join", json={"group": "project", "name": name, "proof": proof})
            return {"Authorization": "Bearer " + r.json()["session_token"]}

        dev = join("developer", "s-dev-0123456789abcdefghijklmnopqrstu")
        rev = join("reviewer", "s-rev-0123456789abcdefghijklmnopqrstu")
        t = http.post(
            "/v1/messages",
            json={"body": "1. line 73 is wrong", "to": "developer", "kind": "findings"},
            headers=rev,
        ).json()["thread"]
        hostile = "fixed <img src=x onerror=alert(1)><b>bold?</b>"
        http.post("/v1/messages", json={"body": hostile, "thread": t}, headers=dev)

        page = browser.new_page()
        problems: list[str] = []
        page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.on("dialog", lambda d: (problems.append("dialog: " + d.message), d.dismiss()))

        # log in with the admin token, pick the group, open the thread
        page.goto(hub.url + "/")
        page.fill("#token-input", "t")
        page.click("#login-form button")
        page.wait_for_selector("#group-select option[value=project]", state="attached")
        page.select_option("#group-select", "project")
        page.click(f'li[data-thread="{t}"]')
        page.wait_for_selector(".msg >> nth=1")
        assert page.inner_text("#live") == "live"

        # agent text is shown, never interpreted
        assert hostile in page.inner_text("#messages")
        assert page.locator(".body img, .body b").count() == 0

        # a message sent by an agent appears live
        http.post("/v1/messages", json={"body": "one more thing", "thread": t}, headers=rev)
        page.wait_for_selector("text=one more thing", timeout=5000)

        # post as a human; it reaches the hub and the agents
        page.fill("#post-body", "go with option B")
        page.click("#post-form button[type=submit]")
        page.wait_for_selector(".msg:has-text('go with option B')", timeout=5000)
        hist = http.get(
            "/v1/admin/history", params={"thread": t}, headers={"Authorization": "Bearer t"}
        ).json()
        assert [(m["from"], m["body"]) for m in hist["messages"]][-1] == (
            "human",
            "go with option B",
        )
        assert "human" in page.inner_text("#thread-meta")

        # events tab shows the audit log
        page.click("#tab-events")
        page.wait_for_selector("#events table")
        assert "send" in page.inner_text("#events")

        # agents panel lists both agents as active
        assert page.locator(".agent .presence.active").count() == 2
        # presence is live: ending the reviewer's session clears its dot without a reload
        http.post("/v1/sessions/end", headers=rev)
        page.wait_for_function(
            "() => document.querySelectorAll('.agent .presence.active').length === 1",
            timeout=5000,
        )
        assert problems == []
        page.close()
