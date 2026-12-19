"""Archiving old rows out of the operational database, and hub stats."""

import hashlib
import json
import re
from pathlib import Path

import httpx
import pytest

from agentbus.clock import FakeClock
from agentbus.hub import archive as archive_mod
from agentbus.hub.state import Hub
from tests.helpers import ADMIN, SECRET_B, ack, bearer, bodies, join, put_blob, read, send

DAY = 86400


async def _scene(client: httpx.AsyncClient, hub: Hub, clock: FakeClock) -> dict:
    """Two days of history: an old closed thread (with an unread message and a blob), an old
    open thread, an ended session, then a recent closed thread."""
    dev = await join(client, "developer")
    rev = await join(client, "reviewer1", secret=SECRET_B)
    blob = (await put_blob(client, dev, b"diff", mime="text/plain")).json()["blob_id"]
    old_closed = (await send(client, dev, "old and done", to="reviewer1", refs=[blob]))["thread"]
    got = await read(client, rev)
    await client.post(f"/v1/deliveries/{got['delivery_id']}/ack", headers=bearer(rev))
    await send(client, dev, "never read", thread=old_closed)
    await client.patch(f"/v1/threads/{old_closed}", json={"status": "closed"}, headers=bearer(dev))
    old_open = (await send(client, rev, "still open", to="developer"))["thread"]
    temp = await join(client, "temp", secret="secret-t-0123456789abcdefghijklmnopqrstuvwx")
    await client.post("/v1/sessions/end", headers=bearer(temp))
    clock.advance(2 * DAY)
    dev = await join(client, "developer")  # resumed: new live sessions
    rev = await join(client, "reviewer1", secret=SECRET_B)
    recent = (await send(client, dev, "recent", to="reviewer1"))["thread"]
    await client.patch(f"/v1/threads/{recent}", json={"status": "closed"}, headers=bearer(dev))
    return {"dev": dev, "rev": rev, "old_closed": old_closed, "old_open": old_open,
            "recent": recent, "blob": blob}  # fmt: skip


def _count(hub: Hub, sql: str, *args) -> int:
    return hub.db.conn().execute(sql, args).fetchone()[0]


async def _archive(client, older_than=1, dry_run=False) -> dict:
    r = await client.post(
        "/v1/admin/archive", json={"older_than_days": older_than, "dry_run": dry_run},
        headers=ADMIN,
    )  # fmt: skip
    assert r.status_code == 200, r.text
    return r.json()


async def test_dry_run_reports_and_changes_nothing(client, hub: Hub, clock: FakeClock):
    s = await _scene(client, hub, clock)
    before = {t: _count(hub, f"SELECT count(*) FROM {t}") for t in archive_mod.TABLES}
    r = await _archive(client, dry_run=True)
    assert r["status"] == "dry_run"
    assert r["counts"]["threads"] == 1 and r["counts"]["messages"] == 2
    assert r["unread_in_selected_threads"] == {"reviewer1": 1}
    assert r["idle_open_threads"] == 1
    assert r["unreferenced_blobs"] == [s["blob"]]
    assert before == {t: _count(hub, f"SELECT count(*) FROM {t}") for t in archive_mod.TABLES}
    assert not hub.config.archive_dir.exists()


async def test_deleting_one_thread_preserves_the_other_item_of_a_live_delivery(client, hub: Hub):
    dev = await join(client, "developer")
    rev = await join(client, "reviewer1", secret=SECRET_B)
    deleted = (await send(client, dev, "delete this", to="reviewer1"))["thread"]
    kept = (await send(client, dev, "keep this", to="reviewer1"))["thread"]
    leased = await read(client, rev)
    assert bodies(leased) == ["delete this", "keep this"]

    response = await client.post(
        "/v1/admin/archive",
        headers=ADMIN,
        json={"threads": [deleted], "include_open": True, "dump": False},
    )
    assert response.status_code == 200, response.text
    assert response.json()["unread_in_selected_threads"] == {"reviewer1": 1}
    assert response.json()["live_leases"] == 1
    assert bodies(await read(client, rev)) == []
    assert (await ack(client, rev, leased["delivery_id"]))["acked"] == 1

    c = hub.db.conn()
    assert c.execute("SELECT thread_id FROM messages").fetchone()[0] == kept
    assert not c.execute("SELECT 1 FROM pending_unacked").fetchall()
    assert not c.execute("PRAGMA foreign_key_check").fetchall()


async def test_archive_moves_exactly_the_old_rows(client, hub: Hub, clock: FakeClock):
    s = await _scene(client, hub, clock)
    unread_before = {
        t["id"]: t["unread_count"]
        for t in (await client.get("/v1/threads", headers=bearer(s["dev"]))).json()
    }
    r = await _archive(client)
    assert r["status"] == "archived"
    d = Path(r["archive_dir"])
    # the files: one JSONL per table plus a manifest whose hashes match
    manifest = json.loads((d / "manifest.json").read_text())
    assert manifest["counts"] == r["counts"] and manifest["cutoff"] == r["cutoff"]
    for name, digest in manifest["files"].items():
        assert hashlib.sha256((d / name).read_bytes()).hexdigest() == digest
    messages = [json.loads(line) for line in (d / "messages.jsonl").read_text().splitlines()]
    assert sorted(m["body"] for m in messages) == ["never read", "old and done"]
    assert d.stat().st_mode & 0o777 == 0o700
    assert all(f.stat().st_mode & 0o777 == 0o600 for f in d.iterdir())
    # the database: the old closed thread is gone, everything else stays
    assert _count(hub, "SELECT count(*) FROM threads WHERE id = ?", s["old_closed"]) == 0
    assert _count(hub, "SELECT count(*) FROM threads WHERE id IN (?, ?)", s["old_open"],
                  s["recent"]) == 2  # fmt: skip
    hits = await client.get("/v1/search", params={"q": "never read"}, headers=bearer(s["dev"]))
    assert hits.json()["results"] == []  # the FTS index followed
    assert _count(hub, "SELECT count(*) FROM blobs") == 1  # blobs are never deleted
    old = r["cutoff"]
    assert _count(hub, "SELECT count(*) FROM events WHERE ts < ? AND type != 'admin'", old) == 0
    assert _count(hub, "SELECT count(*) FROM sessions WHERE ended_at < ?", old) == 0
    # read state of what stays is untouched; live sessions keep working
    unread_after = {
        t["id"]: t["unread_count"]
        for t in (await client.get("/v1/threads", headers=bearer(s["dev"]))).json()
    }
    assert {k: v for k, v in unread_before.items() if k != s["old_closed"]} == unread_after
    await send(client, s["dev"], "still works", thread=s["old_open"])
    # the archive itself is in the audit log
    ev = hub.repo.list_events(type="admin")[-1]
    assert ev["payload"]["action"] == "archive" and ev["payload"]["dir"] == d.name
    assert ev["payload"]["counts"] == r["counts"]
    assert (await _archive(client))["status"] == "nothing_to_archive"


async def test_a_thread_reopened_meanwhile_means_retry(client, hub, clock, monkeypatch):
    s = await _scene(client, hub, clock)
    real = archive_mod._write_files

    def write_then_reopen(*a, **kw):
        real(*a, **kw)
        hub.repo.update_thread(hub.db.conn(), s["old_closed"], title=None, status="open")

    monkeypatch.setattr(archive_mod, "_write_files", write_then_reopen)
    r = await _archive(client)
    assert r["status"] == "retry"
    assert _count(hub, "SELECT count(*) FROM threads WHERE id = ?", s["old_closed"]) == 1
    assert _count(hub, "SELECT count(*) FROM events WHERE ts < ?", r["cutoff"]) > 0
    assert list(hub.config.archive_dir.iterdir()) == []  # the partial dump is gone


async def test_a_failure_in_the_delete_phase_leaves_everything(client, hub, clock, monkeypatch):
    await _scene(client, hub, clock)
    before = {t: _count(hub, f"SELECT count(*) FROM {t}") for t in archive_mod.TABLES}

    def boom(c, sel):
        c.execute("DELETE FROM events")  # partly done, then a failure: must roll back
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(archive_mod, "_delete", boom)
    with pytest.raises(RuntimeError):
        archive_mod.archive(hub, 1, dry_run=False)
    assert before == {t: _count(hub, f"SELECT count(*) FROM {t}") for t in archive_mod.TABLES}
    assert list(hub.config.archive_dir.iterdir()) == []


async def test_archive_validation(client, hub: Hub):
    r = await client.post("/v1/admin/archive", json={"older_than_days": 0}, headers=ADMIN)
    assert r.status_code == 422 and r.json()["error"] == "invalid_older_than"
    r = await client.post("/v1/admin/archive", json={"older_than_days": 1})
    assert r.status_code == 401


async def test_stats(client, hub: Hub, clock: FakeClock):
    s = await _scene(client, hub, clock)
    await read(client, s["rev"])  # a live lease
    r = (await client.get("/v1/admin/stats", headers=ADMIN)).json()
    assert r["tables"]["messages"] == 4 and r["tables"]["blobs"] == 1
    assert r["bytes"]["db"] > 0 and r["bytes"]["blobs"] == 4
    assert r["db_connections"] >= 1
    assert r["events"]["oldest"] < r["events"]["newest"]
    assert r["deliveries"]["acked"] == 1 and r["deliveries"]["leased"] == 1
    await _archive(client)
    r = (await client.get("/v1/admin/stats", headers=ADMIN)).json()
    assert [a["partial"] for a in r["archives"]] == [False]


def test_checkpoint(hub: Hub):
    assert hub.db.checkpoint() is True


@pytest.mark.parametrize("change", ["ack", "join_thread"])
async def test_an_ack_or_join_between_the_phases_means_retry(
    client, hub, clock, monkeypatch, change
):
    """A receipt (or participant) added after phase A would make phase B's
    delete fail a foreign key; it must be a clean `retry`, not a 500."""
    s = await _scene(client, hub, clock)
    leased = await read(client, s["rev"])  # reviewer1 leases the unread message (old_closed)
    assert "never read" in [m["body"] for m in leased["messages"]]
    await join(client, "observer", secret="secret-o-0123456789abcdefghijklmnopqrstuvw")
    real = archive_mod._write_files

    def write_then_change(*a, **kw):
        real(*a, **kw)
        c = hub.db.conn()
        if change == "ack":
            for m in leased["messages"]:
                seq = c.execute("SELECT seq FROM messages WHERE id = ?", (m["id"],)).fetchone()[0]
                c.execute(
                    "INSERT INTO receipts (message_seq, identity_id, acked_at, delivery_id) "
                    "SELECT ?, identity_id, ?, ? FROM deliveries WHERE id = ?",
                    (seq, hub.repo.now(), leased["delivery_id"], leased["delivery_id"]),
                )
        else:
            oid = c.execute("SELECT id FROM identities WHERE name = 'observer'").fetchone()[0]
            hub.repo.add_participant(c, s["old_closed"], oid)

    monkeypatch.setattr(archive_mod, "_write_files", write_then_change)
    r = await _archive(client)
    assert r["status"] == "retry"
    assert _count(hub, "SELECT count(*) FROM threads WHERE id = ?", s["old_closed"]) == 1
    assert list(hub.config.archive_dir.iterdir()) == []


# exact recheck, concurrency, durability, container paths


def _hook_after_dump(monkeypatch, action):
    real = archive_mod._write_files

    def write_then(*a, **kw):
        real(*a, **kw)
        action()

    monkeypatch.setattr(archive_mod, "_write_files", write_then)


@pytest.mark.parametrize("change", ["rename", "swap_member", "reopen_send_close"])
async def test_any_change_to_the_dumped_rows_means_retry(client, hub, clock, monkeypatch, change):
    s = await _scene(client, hub, clock)
    from agentbus.hub import identity, messaging

    def act():
        c = hub.db.conn()
        if change == "rename":
            viewer = identity.admin_viewer(hub, "default")
            messaging.update_thread(hub, viewer, s["old_closed"], title="renamed", status=None,
                                    admin=True)  # fmt: skip
        elif change == "swap_member":  # same participant count, different members
            rid = c.execute("SELECT id FROM identities WHERE name='reviewer1'").fetchone()[0]
            hub.repo.remove_participant(c, s["old_closed"], rid)
            tid = c.execute("SELECT id FROM identities WHERE name='temp'").fetchone()[0]
            hub.repo.add_participant(c, s["old_closed"], tid)
        else:  # reopen -> send -> close, leaving status and the old counts' shape intact
            hub.repo.update_thread(c, s["old_closed"], title=None, status="open")
            hub.repo.insert_message(
                c, thread_id=s["old_closed"], group_id=c.execute(
                    "SELECT group_id FROM threads WHERE id = ?", (s["old_closed"],)).fetchone()[0],
                from_identity=c.execute(
                    "SELECT id FROM identities WHERE name='developer'").fetchone()[0],
                to_identity=None, kind=None, body="late", refs=[],
            )  # fmt: skip
            hub.repo.update_thread(c, s["old_closed"], title=None, status="closed")

    _hook_after_dump(monkeypatch, act)
    r = await _archive(client)
    assert r["status"] == "retry"
    assert _count(hub, "SELECT count(*) FROM threads WHERE id = ?", s["old_closed"]) == 1
    assert list(hub.config.archive_dir.iterdir()) == []


async def test_a_concurrent_archive_is_refused_and_cannot_touch_the_first(
    client, hub, clock, monkeypatch
):
    await _scene(client, hub, clock)
    seen = {}

    def second_archive():
        try:
            archive_mod.archive(hub, 1, dry_run=False)
        except Exception as e:
            seen["error"] = e

    _hook_after_dump(monkeypatch, second_archive)
    r = await _archive(client)
    assert r["status"] == "archived"
    assert getattr(seen["error"], "error", None) == "archive_in_progress"
    d = Path(r["archive_dir"])
    events = (d / "events.jsonl").read_text().splitlines()
    assert len(events) == r["counts"]["events"] > 0  # the first run's dump is intact


def test_archive_dirs_have_unique_names(hub: Hub):
    names = set()
    for _ in range(5):
        hub.repo.add_event(hub.db.conn(), "send", payload={})  # something old to move
        hub.clock.advance(3 * DAY)
        r = archive_mod.archive(hub, 1, dry_run=False)
        names.add(Path(r["archive_dir"]).name)
    assert len(names) == 5 and all("-" in n for n in names)


async def test_a_failed_directory_fsync_before_phase_b_deletes_nothing(
    client, hub, clock, monkeypatch
):
    await _scene(client, hub, clock)
    before = {t: _count(hub, f"SELECT count(*) FROM {t}") for t in archive_mod.TABLES}
    real = archive_mod._fsync_dir
    root = hub.config.archive_dir

    def failing(path):
        if Path(path) == root:
            raise OSError("fsync failed")
        real(path)

    monkeypatch.setattr(archive_mod, "_fsync_dir", failing)
    with pytest.raises(OSError):
        archive_mod.archive(hub, 1, dry_run=False)
    assert before == {t: _count(hub, f"SELECT count(*) FROM {t}") for t in archive_mod.TABLES}
    assert list(root.iterdir()) == []


def test_container_keeps_every_store_on_the_data_volume():
    """The archive must live on the persistent volume like the database and blobs."""
    text = (Path(__file__).parent.parent / "Containerfile").read_text()
    env = dict(re.findall(r"\b(BUS_[A-Z_]+)=(\S+)", text))
    assert "VOLUME /data" in text
    for key in ("BUS_DB_PATH", "BUS_BLOB_DIR", "BUS_ARCHIVE_DIR"):
        assert env[key].rstrip("\\").startswith("/data/"), key


async def test_archive_works_past_the_sql_variable_limit(client, hub, clock):
    """No bound key lists, so a large backlog can't hit SQLITE_LIMIT_VARIABLE_NUMBER."""
    import sqlite3

    s = await _scene(client, hub, clock)
    c = hub.db.conn()
    dev_id = c.execute("SELECT id FROM identities WHERE name='developer'").fetchone()[0]
    gid = c.execute("SELECT group_id FROM threads WHERE id = ?", (s["old_closed"],)).fetchone()[0]
    with hub.db.transaction() as tc:
        for i in range(60):
            hub.repo.insert_message(
                tc, thread_id=s["old_closed"], group_id=gid, from_identity=dev_id,
                to_identity=None, kind=None, body=f"bulk {i}", refs=[],
            )  # fmt: skip
    c.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32)
    try:
        dry = archive_mod.archive(hub, 1, dry_run=True)
        assert dry["counts"]["messages"] == 62
        r = archive_mod.archive(hub, 1, dry_run=False)
    finally:
        c.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32766)
    assert r["status"] == "archived" and r["counts"]["messages"] == 62
    assert _count(hub, "SELECT count(*) FROM messages WHERE thread_id = ?", s["old_closed"]) == 0


async def test_stats_redelivery_means_same_recipient_twice(client, hub: Hub, clock: FakeClock):
    """Fan-out to two recipients isn't redelivery; a lease that expired and was
    delivered again to the same recipient is."""
    dev = await join(client, "developer")
    rev = await join(client, "reviewer1", secret=SECRET_B)
    third = await join(client, "lead", secret="secret-l-0123456789abcdefghijklmnopqrstuvwx")
    await send(client, dev, "to everyone", to="*")
    for token in (rev, third):
        got = await read(client, token)
        await client.post(f"/v1/deliveries/{got['delivery_id']}/ack", headers=bearer(token))
    r = (await client.get("/v1/admin/stats", headers=ADMIN)).json()
    assert r["deliveries"]["redelivered_messages"] == 0
    await send(client, dev, "again", to="reviewer1")
    await read(client, rev)  # leased, never acked
    clock.advance(hub.config.delivery_lease_s + 1)
    await read(client, rev)  # delivered again to the same recipient
    r = (await client.get("/v1/admin/stats", headers=ADMIN)).json()
    assert r["deliveries"]["redelivered_messages"] == 1
