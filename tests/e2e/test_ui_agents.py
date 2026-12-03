"""Agents' activity and notification status: the Threads pane shows activity and
Manage's Agents table the notifications."""

from pathlib import Path

import httpx

from agentbus.proof import compute_proof
from tests.hubproc import running_hub


def test_agents_panel_activity(browser, tmp_path: Path):
    with running_hub(tmp_path) as hub:
        http = httpx.Client(base_url=hub.url, timeout=30)

        def join(name: str, secret: str, push=None) -> dict:
            proof = compute_proof(secret, "project", name)
            body = {"group": "project", "name": name, "proof": proof, "push": push}
            r = http.post("/v1/join", json=body)
            return {"Authorization": "Bearer " + r.json()["session_token"]}

        join("lead", "s-lead-0123456789abcdefghijklmnopqrst", push="claude")
        w1 = join("w1", "s-w1-0123456789abcdefghijklmnopqrstu")

        page = browser.new_page()
        problems: list[str] = []
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.goto(hub.url + "/")
        page.fill("#token-input", "t")
        page.click("#login-form button")
        page.wait_for_selector("#group-select option[value=project]", state="attached")
        page.select_option("#group-select", "project")
        page.wait_for_selector(".agent >> nth=1")
        assert "active · last bus call" in page.inner_text("#people-list")
        assert page.locator(".agents-pane button[data-action]").count() == 0

        # w1 leaves: shown offline
        http.post("/v1/sessions/end", headers=w1)
        page.wait_for_selector("#people-list :text('offline · last seen')", timeout=5000)

        # notifications are on Manage
        page.click("#tab-manage")
        lead = page.locator('#m-agent-table tr[data-agent="lead"]')
        lead.wait_for()
        assert "on (claude)" in lead.inner_text()
        assert "off" in page.inner_text('#m-agent-table tr[data-agent="w1"]')
        assert problems == []
