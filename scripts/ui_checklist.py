"""A scripted pass over the UI, in the installed Chrome.

    uv run python scripts/ui_checklist.py <scratch-dir>

Starts a throwaway hub (port 18811) on <scratch-dir>, seeds a conversation, drives the UI, and
prints PASS/FAIL per item; screenshots and ck-results.json land in <scratch-dir>.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright

sys.path.insert(0, os.getcwd())
from agentbus.proof import compute_proof

S = Path(sys.argv[1])
PORT = 18811
URL = f"http://127.0.0.1:{PORT}"
TOKEN = "ui-admin-token"
A = {"Authorization": "Bearer " + TOKEN}
for f in S.glob("ck.sqlite*"):
    f.unlink()
env = dict(
    os.environ,
    ADMIN_TOKEN=TOKEN,
    BUS_PORT=str(PORT),
    BUS_DB_PATH=str(S / "ck.sqlite"),
    BUS_BLOB_DIR=str(S / "ckblobs"),
)
hub_log = (S / "ck-hub.log").open("w")  # kept open as long as the hub runs
hub = subprocess.Popen([".venv/bin/agentbus-hub"], env=env, stderr=hub_log)
results = []


def check(name, ok, note=""):
    results.append((name, bool(ok), note))
    print(("PASS " if ok else "FAIL ") + name + (f" — {note}" if note else ""))


try:
    for _ in range(50):
        try:
            httpx.get(URL + "/v1/health")
            break
        except httpx.TransportError:
            time.sleep(0.1)
    c = httpx.Client(base_url=URL)

    def join(name, group="project"):
        s = f"s-{name}-0123456789abcdefghijklmnopqrstu"
        r = c.post(
            "/v1/join", json={"group": group, "name": name, "proof": compute_proof(s, group, name)}
        )
        return {"Authorization": "Bearer " + r.json()["session_token"]}

    def group_locked() -> bool:
        groups = c.get("/v1/admin/groups", headers=A).json()
        return next(g for g in groups if g["name"] == "project")["locked"]

    dev, rev = join("developer"), join("reviewer")
    join("spare")
    t = c.post(
        "/v1/messages",
        json={"body": "parser drops commas", "to": "developer", "kind": "findings"},
        headers=rev,
    ).json()["thread"]
    blob = c.post(
        "/v1/blobs",
        content=b"\x00\x01binary\xff",
        headers={**dev, "Content-Type": "application/octet-stream", "X-Blob-Name": "dump.bin"},
    ).json()["blob_id"]
    c.post(
        "/v1/messages",
        json={"body": "fixed; dump attached", "thread": t, "refs": [blob]},
        headers=dev,
    )
    c.post(
        "/v1/messages",
        json={"body": "unrelated parser note from developer", "to": "reviewer"},
        headers=dev,
    )
    with sync_playwright() as p:
        b = p.chromium.launch(channel="chrome")
        ctx = b.new_context(
            accept_downloads=True,
            viewport={"width": 1400, "height": 860},
            permissions=["clipboard-read", "clipboard-write"],
        )
        pg = ctx.new_page()
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.on("dialog", lambda d: d.accept())
        pg.goto(URL + f"/ui/#project/{t}")
        pg.fill("#token-input", TOKEN)
        pg.click("#login-form button")
        pg.wait_for_selector("text=parser drops commas")
        pg.wait_for_selector("#live.on")
        # exports
        with pg.expect_download() as d:
            pg.click("#export-md")
        md = Path(d.value.path()).read_text()
        check(
            "Export .md downloads the transcript",
            md.startswith("# Untitled thread") and "parser drops commas" in md,
            d.value.suggested_filename,
        )
        with pg.expect_download() as d:
            pg.click("#export-json")
        js = json.loads(Path(d.value.path()).read_text())
        check(
            "Export .json downloads data incl. events",
            len(js["messages"]) == 2 and js.get("events"),
            d.value.suggested_filename,
        )
        pg.click("#copy-prompt")
        pg.wait_for_selector("#toast:not([hidden])")
        clip = pg.evaluate("navigator.clipboard.readText()")
        check(
            "Copy as reviewer prompt: preamble + transcript on the clipboard",
            clip.startswith("Below is a transcript of AI agents") and "parser drops commas" in clip,
        )
        # blob download (binary: no Show button)
        check(
            "Binary blob offers Download but not Show",
            pg.locator(".ref button:text('Download')").count() == 1
            and pg.locator(".ref button:text('Show')").count() == 0,
        )
        with pg.expect_download() as d:
            pg.click(".ref button:text('Download')")
        check(
            "Blob download is byte-exact",
            Path(d.value.path()).read_bytes() == b"\x00\x01binary\xff",
            d.value.suggested_filename,
        )
        # events/deliveries after an agent reads and acks
        r = c.get("/v1/inbox", headers=rev).json()
        c.post(f"/v1/deliveries/{r['delivery_id']}/ack", headers=rev)
        pg.click("#tab-events")
        pg.wait_for_selector("#events table")
        pg.click("#events button:text('Refresh')")
        pg.wait_for_selector("#events .badge:text('acked')")
        check(
            "Events tab shows deliveries with state",
            pg.locator("#events .badge:text('acked')").count() >= 1,
        )
        pg.screenshot(path=str(S / "ck-events.png"))
        pg.click("#tab-messages")
        # search with sender filter
        pg.fill("#search-input", "parser")
        pg.press("#search-input", "Enter")
        pg.wait_for_selector("#search-results li")
        n_all = pg.locator("#search-results li").count()
        pg.select_option("#search-agent", "developer")
        pg.wait_for_timeout(400)
        n_dev = pg.locator("#search-results li").count()
        check("Search + sender filter", n_all == 2 and n_dev == 1, f"{n_all} → {n_dev}")
        pg.check("#search-raw")
        pg.fill("#search-input", "parser AND commas")
        pg.press("#search-input", "Enter")
        pg.wait_for_timeout(400)
        pg.select_option("#search-agent", "")
        pg.wait_for_timeout(400)
        check("FTS5 syntax toggle", pg.locator("#search-results li").count() == 1)
        pg.click("#search-close")
        # group lock: toggled in Manage, shown as a badge on Threads
        pg.click("#tab-manage")
        lock = "#m-group-table tr[data-group=project] [data-action=lock-group]"
        pg.click(lock)
        pg.wait_for_selector(f"{lock}:text('Unlock')")
        locked = group_locked()
        pg.click(lock)
        pg.wait_for_selector(f"{lock}:text('Lock')")
        unlocked = group_locked()
        pg.click("#tab-threads")
        check("Group lock toggle round-trips", locked is True and unlocked is False)
        # agent actions, on Manage (Release and Retire through its confirm box)
        pg.click("#tab-manage")
        spare = pg.locator('#m-agent-table tr[data-group="project"][data-agent="spare"]')
        spare.locator("button[data-action=read-only]").click()
        pg.wait_for_timeout(500)
        ro = {a["name"]: a for a in c.get("/v1/admin/agents?group=project", headers=A).json()}[
            "spare"
        ]["read_only"]
        spare.locator("button[data-action=read-only]").click()
        pg.wait_for_timeout(500)
        ro2 = {a["name"]: a for a in c.get("/v1/admin/agents?group=project", headers=A).json()}[
            "spare"
        ]["read_only"]
        check("Read-only toggle", ro is True and ro2 is False)
        spare.locator("button[data-action=release]").click()
        pg.click("#m-agent-confirm")
        pg.wait_for_selector('#m-agent-table tr[data-agent="spare"]:has-text("released")')
        check(
            "Release (with confirm)",
            {a["name"]: a for a in c.get("/v1/admin/agents?group=project", headers=A).json()}[
                "spare"
            ]["released"],
        )
        spare.locator("button[data-action=retire]").click()
        pg.click("#m-agent-confirm")
        pg.wait_for_timeout(600)
        check(
            "Retire (with confirm)",
            "spare"
            not in [a["name"] for a in c.get("/v1/admin/agents?group=project", headers=A).json()],
        )
        pg.click("#tab-threads")
        # new thread as human
        pg.click("#new-thread-btn")
        pg.fill("#nt-to", "*")
        pg.fill("#nt-body", "Standup: status, please")
        pg.click("#new-thread-form button[type=submit]")
        pg.wait_for_selector("#thread-view .msg:has-text('Standup: status, please')")
        check("New thread (to=*) as human", "human" in pg.inner_text("#thread-meta"))
        # dark mode
        pg.emulate_media(color_scheme="dark")
        pg.screenshot(path=str(S / "ck-dark.png"))
        check("No page errors", not errors, "; ".join(errors))
        b.close()
finally:
    hub.terminate()
    hub.wait(10)
(S / "ck-results.json").write_text(json.dumps(results))
