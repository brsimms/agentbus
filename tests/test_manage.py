"""Scoped archives, delete without a dump, group delete, and the
listings the Manage page reads. Same two-phase path as tests/test_archive.py."""

import asyncio
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from agentbus.clock import FakeClock
from agentbus.hub import archive as archive_mod
from agentbus.hub import identity
from agentbus.hub.state import Hub
from tests.helpers import (
    ADMIN,
    SECRET_B,
    assert_error,
    bearer,
    join,
    put_blob,
    read,
    send,
)

DAY = 86400
SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"
SECRET_D = "secret-d-0123456789abcdefghijklmnopqrstuvwxyz"


def _count(hub: Hub, sql: str, *args) -> int:
    return hub.db.conn().execute(sql, args).fetchone()[0]


async def _post(client, **body) -> httpx.Response:
    return await client.post("/v1/admin/archive", json=body, headers=ADMIN)


async def _ok(client, **body) -> dict:
    r = await _post(client, **body)
    assert r.status_code == 200, r.text
    return r.json()


async def _close(client, token: str, thread: str) -> None:
    r = await client.patch(
        f"/v1/threads/{thread}", json={"status": "closed"}, headers=bearer(token)
    )
    assert r.status_code == 200, r.text


async def _two_groups(client, clock: FakeClock) -> dict:
    """Old history in two groups (`default` and `proj`), then two days pass."""
    a = await join(client, "a")
    b = await join(client, "b", secret=SECRET_B)
    d_old = (await send(client, a, "default old", to="b"))["thread"]
    await _close(client, a, d_old)
    p1 = await join(client, "p1", group="proj", secret=SECRET_C)
    p2 = await join(client, "p2", group="proj", secret=SECRET_D)
    p_old = (await send(client, p1, "proj old", to="p2"))["thread"]
    await _close(client, p1, p_old)
    p_open = (await send(client, p2, "proj still open", to="p1"))["thread"]
    await client.post("/v1/sessions/end", headers=bearer(p2))  # an ended session in proj
    await client.post("/v1/sessions/end", headers=bearer(b))  # and one in default
    clock.advance(2 * DAY)
    a = await join(client, "a")
    b = await join(client, "b", secret=SECRET_B)
    p1 = await join(client, "p1", group="proj", secret=SECRET_C)
    p2 = await join(client, "p2", group="proj", secret=SECRET_D)
    return {"a": a, "b": b, "p1": p1, "p2": p2, "d_old": d_old, "p_old": p_old,
            "p_open": p_open}  # fmt: skip


def _gid(hub: Hub, name: str) -> str:
    return hub.repo.get_group(name).id  # type: ignore[union-attr]


# scoped archive


async def test_age_plus_group_takes_only_that_groups_rows(client, hub: Hub, clock: FakeClock):
    s = await _two_groups(client, clock)
    proj, default = _gid(hub, "proj"), _gid(hub, "default")
    default_events = _count(hub, "SELECT count(*) FROM events WHERE group_id = ?", default)
    r = await _ok(client, older_than_days=1, group="proj")
    assert r["status"] == "archived" and r["scope"]["group"] == "proj"
    assert r["counts"]["threads"] == 1 and r["counts"]["sessions"] >= 1
    assert [t["id"] for t in r["threads"]] == [s["p_old"]]
    assert r["idle_open_threads"] == 1  # proj's open thread stays
    # proj's old closed thread, old events and ended sessions are gone; default is untouched
    assert _count(hub, "SELECT count(*) FROM threads WHERE id = ?", s["p_old"]) == 0
    assert _count(hub, "SELECT count(*) FROM threads WHERE id = ?", s["d_old"]) == 1
    assert _count(hub, "SELECT count(*) FROM events WHERE group_id = ? AND ts < ?",
                  proj, r["cutoff"]) == 0  # fmt: skip
    assert _count(hub, "SELECT count(*) FROM events WHERE group_id = ?", default) >= default_events
    assert (
        _count(
            hub,
            """SELECT count(*) FROM sessions s JOIN identities i ON i.id = s.identity_id
                          WHERE i.group_id = ? AND s.ended_at < ?""",
            default,
            r["cutoff"],
        )
        > 0
    )
    manifest = json.loads((Path(r["archive_dir"]) / "manifest.json").read_text())
    assert manifest["action"] == "archive" and manifest["scope"]["group"] == "proj"
    ev = hub.repo.list_events(type="admin")[-1]
    assert ev["group_id"] == proj and ev["payload"]["scope"]["group"] == "proj"


async def test_named_threads_go_whatever_their_age(client, hub: Hub, clock: FakeClock):
    s = await _two_groups(client, clock)
    recent = (await send(client, s["a"], "brand new", to="b"))["thread"]
    await _close(client, s["a"], recent)
    events_before = _count(hub, "SELECT count(*) FROM events")
    r = await _ok(client, threads=[recent, s["p_open"]], dry_run=True)
    assert r["counts"]["threads"] == 1 and r["skipped_open_threads"] == [s["p_open"]]
    assert r["counts"]["events"] == 0 and r["counts"]["sessions"] == 0
    r = await _ok(client, threads=[recent, s["p_open"]])
    assert r["status"] == "archived"
    assert _count(hub, "SELECT count(*) FROM threads WHERE id = ?", recent) == 0
    assert _count(hub, "SELECT count(*) FROM threads WHERE id = ?", s["p_open"]) == 1
    assert _count(hub, "SELECT count(*) FROM events") == events_before + 1  # only the audit event
    # with include_open the open one goes too, and its unread message is reported
    r = await _ok(client, threads=[s["p_open"]], include_open=True, dry_run=True)
    assert r["counts"]["threads"] == 1 and r["unread_in_selected_threads"] == {"p1": 1}
    assert r["skipped_open_threads"] == []


async def test_scope_validation(client, hub: Hub, clock: FakeClock):
    s = await _two_groups(client, clock)
    assert_error(await _post(client), 422, "invalid_scope")
    assert_error(await _post(client, threads=[]), 422, "invalid_scope")
    assert_error(await _post(client, older_than_days=1, threads=[s["d_old"]]), 422, "invalid_scope")
    assert_error(await _post(client, older_than_days=1, include_open=True), 422, "invalid_scope")
    assert_error(await _post(client, older_than_days=0, group="proj"), 422, "invalid_older_than")
    assert_error(await _post(client, older_than_days=1, group="nope"), 404, "group_not_found")
    body = assert_error(await _post(client, threads=["t_missing"]), 422, "unknown_threads")
    assert body["detail"] == {"threads": ["t_missing"]}
    # a thread of another group, named with a group, is unknown there
    r = await _post(client, threads=[s["d_old"]], group="proj")
    assert assert_error(r, 422, "unknown_threads")["detail"] == {"threads": [s["d_old"]]}


# delete without a dump


async def test_delete_without_a_dump_writes_nothing(client, hub: Hub, clock: FakeClock):
    s = await _two_groups(client, clock)
    r = await _ok(client, threads=[s["p_old"]], dump=False)
    assert r["status"] == "deleted" and r["written_to_disk"] is False
    assert "archive_dir" not in r
    assert not hub.config.archive_dir.exists()
    assert _count(hub, "SELECT count(*) FROM threads WHERE id = ?", s["p_old"]) == 0
    ev = hub.repo.list_events(type="admin")[-1]
    assert ev["payload"]["action"] == "delete" and ev["payload"]["dir"] is None
    assert ev["payload"]["counts"] == r["counts"]


async def test_delete_without_a_dump_still_rechecks(client, hub: Hub, clock, monkeypatch):
    s = await _two_groups(client, clock)
    real, calls = archive_mod.select, []

    def select(c, scope, p):
        calls.append(1)
        if len(calls) == 2:  # phase B, inside the write transaction: a rename sneaks in first
            c.execute("UPDATE threads SET title = 'renamed' WHERE id = ?", (s["p_old"],))
        return real(c, scope, p)

    monkeypatch.setattr(archive_mod, "select", select)
    r = await _ok(client, threads=[s["p_old"]], dump=False)
    assert r["status"] == "retry"
    row = hub.db.conn().execute("SELECT title FROM threads WHERE id = ?", (s["p_old"],)).fetchone()
    assert row is not None and row["title"] != "renamed"  # rolled back, nothing deleted


# events of a removed thread


async def test_events_of_a_removed_thread_still_render(client, hub: Hub, clock: FakeClock):
    s = await _two_groups(client, clock)
    await _ok(client, threads=[s["d_old"]], dump=False)
    r = await client.get("/v1/admin/events", params={"thread": s["d_old"]}, headers=ADMIN)
    assert r.status_code == 200, r.text
    events = r.json()["events"]
    assert events and all(e["thread"] == s["d_old"] and e["group"] == "default" for e in events)
    r = await client.get("/v1/admin/events", params={"group": "default"}, headers=ADMIN)
    assert any(e["thread"] == s["d_old"] for e in r.json()["events"])


# group delete


async def _busy_group(client, hub: Hub) -> dict:
    """`proj` with everything a group can hold: an active agent, an ended session, a retired
    identity, a human, blobs, open and closed threads, and a leased delivery. `default` holds
    a bystander thread that must survive."""
    by = await join(client, "bystander")
    other = await join(client, "other", secret=SECRET_B)
    keep = (await send(client, by, "survives", to="other"))["thread"]
    dev = await join(client, "dev", group="proj", secret=SECRET_C)
    rev = await join(client, "rev", group="proj", secret=SECRET_D)
    gone = await join(client, "gone", group="proj", secret="secret-g-0123456789abcdefghijklmnopq")
    await client.post("/v1/admin/identities/proj/gone/retire", headers=ADMIN)
    assert gone
    blob = (await put_blob(client, dev, b"blob bytes", mime="text/plain")).json()["blob_id"]
    closed = (await send(client, dev, "done", to="rev", refs=[blob]))["thread"]
    await _close(client, dev, closed)
    opened = (await send(client, rev, "pending", to="dev"))["thread"]
    leased = await read(client, dev)  # dev leases "pending" and never acks
    assert leased["delivery_id"]
    r = await client.post("/v1/admin/messages", headers=ADMIN, json={
        "as": {"group": "proj", "name": "boss"}, "body": "from a human", "to": "dev"})  # fmt: skip
    assert r.status_code == 200, r.text
    await client.post("/v1/sessions/end", headers=bearer(rev))
    return {"dev": dev, "keep": keep, "blob": blob, "closed": closed,
            "open": [opened, r.json()["thread"]], "other": other}  # fmt: skip


async def _close_all(client, s: dict) -> None:
    for t in s["open"]:
        r = await client.patch(f"/v1/admin/threads/{t}", json={"status": "closed"}, headers=ADMIN)
        assert r.status_code == 200, r.text


def _group_rows(hub: Hub, gid: str) -> int:
    return sum(
        _count(hub, f"SELECT count(*) FROM {t} WHERE {cond}", *([gid] * cond.count("?")))
        for t, cond in {
            "groups": "id = ?", "identities": "group_id = ?", "threads": "group_id = ?",
            "messages": "group_id = ?", "blobs": "group_id = ?", "events": "group_id = ?",
            "sessions": "identity_id IN (SELECT id FROM identities WHERE group_id = ?)",
        }.items()
    )  # fmt: skip


async def test_group_delete_is_refused_while_in_use_then_forced(client, hub: Hub):
    s = await _busy_group(client, hub)
    assert hub.db.conn().execute("PRAGMA foreign_keys").fetchone()[0] == 1  # FKs enforced
    gid = _gid(hub, "proj")
    r = await client.delete("/v1/admin/groups/proj", params={"dry_run": True}, headers=ADMIN)
    preview = r.json()
    assert preview["status"] == "dry_run"
    assert preview["blocked_by"] == {"active_agents": ["dev"], "open_threads": 2}
    assert preview["counts"]["identities"] == 4 and preview["counts"]["blobs"] == 1
    assert preview["blob_bytes"] == len(b"blob bytes") and preview["live_leases"] == 1
    body = assert_error(await client.delete("/v1/admin/groups/proj", headers=ADMIN), 409,
                        "group_in_use")  # fmt: skip
    assert body["detail"]["active_agents"] == ["dev"]
    assert _group_rows(hub, gid) > 0
    r = await client.delete("/v1/admin/groups/proj", params={"force": True}, headers=ADMIN)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "archived"
    assert _group_rows(hub, gid) == 0
    assert _count(hub, "SELECT count(*) FROM threads WHERE id = ?", s["keep"]) == 1  # bystander
    assert not (hub.config.blob_dir / gid).exists()
    # the dump: every table, plus the blob file, all hashed
    d = Path(out["archive_dir"])
    manifest = json.loads((d / "manifest.json").read_text())
    assert manifest["action"] == "delete_group" and manifest["missing_blob_files"] == []
    assert (d / "blobs" / s["blob"]).read_bytes() == b"blob bytes"
    for name, digest in manifest["files"].items():
        assert hashlib.sha256((d / name).read_bytes()).hexdigest() == digest
    assert {f"{t}.jsonl" for t in archive_mod.GROUP_TABLES} <= set(manifest["files"])
    # the audit event survives the group (no group id) and says it was forced
    ev = hub.repo.list_events(type="admin")[-1]
    assert ev["group_id"] is None and ev["payload"]["action"] == "delete_group"
    assert ev["payload"]["forced"] is True
    assert ev["payload"]["overrode"] == {"active_agents": ["dev"], "open_threads": 2}
    # the deleted session is told so; a rejoin re-creates the group, unlocked and empty
    r = await client.get("/v1/inbox", headers=bearer(s["dev"]))
    assert_error(r, 401, "unauthorized")
    await join(client, "dev", group="proj", secret=SECRET_C)
    assert hub.repo.get_group("proj").locked is False  # type: ignore[union-attr]


async def test_group_delete_without_force_after_lock_and_retire(client, hub: Hub):
    """The intended procedure: lock, end its sessions, close or accept, delete."""
    s = await _busy_group(client, hub)
    await client.post("/v1/admin/groups/proj/lock", headers=ADMIN)
    await client.post("/v1/admin/identities/proj/dev/retire", headers=ADMIN)
    await _close_all(client, s)
    r = await client.delete("/v1/admin/groups/proj", params={"dump": False}, headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "deleted" and not hub.config.archive_dir.exists()
    assert hub.repo.get_group("proj") is None
    ev = hub.repo.list_events(type="admin")[-1]
    assert ev["payload"]["forced"] is False and ev["payload"]["dump"] is False


async def test_group_delete_guard_is_rechecked_under_the_write_lock(client, hub, monkeypatch):
    """An agent whose heartbeat had lapsed comes back between the phases: only heartbeat
    columns change (no retry), so the guard itself must refuse in phase B."""
    s = await _busy_group(client, hub)
    await _close_all(client, s)
    hub.clock.advance(hub.config.liveness_grace_s + 1)  # type: ignore[attr-defined]
    real = archive_mod._write_files

    def write_then_return(*a, **kw):
        real(*a, **kw)
        identity.authenticate(hub, s["dev"])

    monkeypatch.setattr(archive_mod, "_write_files", write_then_return)
    r = await client.delete("/v1/admin/groups/proj", headers=ADMIN)
    assert assert_error(r, 409, "group_in_use")["detail"]["active_agents"] == ["dev"]
    assert hub.repo.get_group("proj") is not None
    assert list(hub.config.archive_dir.iterdir()) == []


async def test_a_reopen_between_the_phases_means_retry(client, hub, monkeypatch):
    s = await _busy_group(client, hub)
    await client.post("/v1/admin/identities/proj/dev/retire", headers=ADMIN)
    await _close_all(client, s)
    real = archive_mod._write_files

    def write_then_reopen(*a, **kw):
        real(*a, **kw)
        hub.repo.update_thread(hub.db.conn(), s["open"][0], title=None, status="open")

    monkeypatch.setattr(archive_mod, "_write_files", write_then_reopen)
    r = await client.delete("/v1/admin/groups/proj", headers=ADMIN)
    # the reopen changed a dumped row, so the exact recheck catches it first
    assert r.json()["status"] == "retry"
    assert hub.repo.get_group("proj") is not None
    assert list(hub.config.archive_dir.iterdir()) == []


async def test_forced_delete_survives_a_heartbeat_between_the_phases(client, hub, monkeypatch):
    """A live agent's heartbeat changes only heartbeat columns; it must not make a
    forced delete retry."""
    s = await _busy_group(client, hub)
    real = archive_mod._write_files

    def write_then_heartbeat(*a, **kw):
        real(*a, **kw)
        hub.clock.advance(1)  # type: ignore[attr-defined]
        identity.authenticate(hub, s["dev"])  # heartbeat + last_seen, as any bus call does

    monkeypatch.setattr(archive_mod, "_write_files", write_then_heartbeat)
    r = await client.delete("/v1/admin/groups/proj", params={"force": True}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["status"] == "archived", r.text
    assert hub.repo.get_group("proj") is None


async def test_forced_delete_answers_a_blocked_read_at_once(client, hub: Hub):
    """A read blocked on a deleted session returns promptly (401) and leases
    nothing, rather than at its timeout."""
    s = await _busy_group(client, hub)
    fresh = await join(client, "waiter", group="proj", secret=SECRET_B)
    sid = identity.authenticate(hub, fresh).session_id
    task = asyncio.create_task(client.get(
        "/v1/inbox", params={"wait": "true", "timeout_s": 30}, headers=bearer(fresh)))  # fmt: skip
    deadline = asyncio.get_running_loop().time() + 5
    while hub.notifier.waiter_count() < 1:
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    started = asyncio.get_running_loop().time()
    r = await client.delete("/v1/admin/groups/proj", params={"force": True}, headers=ADMIN)
    assert r.status_code == 200, r.text
    got = await asyncio.wait_for(task, 2)
    assert asyncio.get_running_loop().time() - started < 1.5
    body = assert_error(got, 401, "session_ended")
    assert body["detail"] == {"reason": "group_deleted"}
    assert _count(hub, "SELECT count(*) FROM deliveries WHERE session_id = ?", sid) == 0
    assert _count(hub, "SELECT count(*) FROM sessions WHERE id = ?", sid) == 0
    assert hub.notifier.waiter_count() == 0 and s


async def test_forced_delete_closes_the_groups_streams(client, hub: Hub):
    from agentbus.hub.routes.stream import _events
    from tests.test_ui_backend import _frame

    await _busy_group(client, hub)
    fresh = await join(client, "watcher", group="proj", secret=SECRET_B)
    caller = identity.authenticate(hub, fresh)
    agent = _events(hub, caller.group_id, {"group": "proj"}, caller)
    admin = _events(hub, caller.group_id, {"group": "proj"})
    everything = _events(hub, None, {"group": None})
    for gen in (agent, admin, everything):
        assert (await _frame(gen))[0] == "hello"
    r = await client.delete("/v1/admin/groups/proj", params={"force": True}, headers=ADMIN)
    assert r.status_code == 200, r.text
    event, data = await _frame(agent)
    assert event == "error" and data["error"] == "session_ended"
    event, data = await _frame(admin)
    assert (event, data) == ("group_deleted", {"group": "proj"})
    for gen in (agent, admin):
        with pytest.raises(StopAsyncIteration):
            await gen.__anext__()
    event, data = await _frame(everything)  # the hub-wide stream hears about it and stays
    assert (event, data) == ("group_deleted", {"group": "proj"})
    await everything.aclose()


async def test_group_delete_of_an_unknown_group(client, hub: Hub):
    assert_error(await client.delete("/v1/admin/groups/nope", headers=ADMIN), 404,
                 "group_not_found")  # fmt: skip


# listings


async def test_groups_list_has_the_manage_counts(client, hub: Hub):
    await _busy_group(client, hub)
    rows = {g["name"]: g for g in (await client.get("/v1/admin/groups", headers=ADMIN)).json()}
    p = rows["proj"]
    assert (p["agents_active"], p["agents_total"], p["humans"]) == (1, 2, 1)
    assert (p["threads_open"], p["threads_closed"]) == (2, 1)  # incl. the human's thread
    assert p["messages"] == 3 and (p["blobs"], p["blob_bytes"]) == (1, len(b"blob bytes"))
    assert p["last_activity"] and rows["default"]["messages"] == 1


async def test_group_stats(client, hub: Hub):
    await _busy_group(client, hub)
    r = (await client.get("/v1/admin/stats", params={"group": "proj"}, headers=ADMIN)).json()
    assert r["group"] == "proj" and r["tables"]["groups"] == 1
    assert r["tables"]["messages"] == 3 and r["tables"]["blobs"] == 1
    assert r["blob_bytes"] == len(b"blob bytes") and "bytes" not in r and "archives" not in r
    assert r["deliveries"]["leased"] == 1
    whole = (await client.get("/v1/admin/stats", headers=ADMIN)).json()
    assert whole["tables"]["messages"] == 4 and "bytes" in whole
    assert_error(await client.get("/v1/admin/stats", params={"group": "nope"}, headers=ADMIN),
                 404, "group_not_found")  # fmt: skip


async def test_archives_list(client, hub: Hub, clock: FakeClock):
    s = await _two_groups(client, clock)
    assert (await client.get("/v1/admin/archives", headers=ADMIN)).json() == []
    await _ok(client, older_than_days=1)
    await _ok(client, threads=[s["p_open"]], include_open=True)
    old = hub.config.archive_dir / "20250101T000000000Z-abcdef"  # an older archive
    old.mkdir()
    (old / "manifest.json").write_text(json.dumps({"created_at": "2025", "cutoff": "x",
                                                   "counts": {"events": 1}}))  # fmt: skip
    (hub.config.archive_dir / "20250102T000000000Z-ffffff.partial").mkdir()
    rows = (await client.get("/v1/admin/archives", headers=ADMIN)).json()
    assert len(rows) == 4
    legacy, partial = rows[0], rows[1]  # sorted by name: the 2025 ones first
    assert legacy["action"] == "archive" and legacy["scope"]["whole_group"] is False
    assert partial["partial"] is True and partial["manifest_error"] == "FileNotFoundError"
    scopes = sorted((r["scope"]["older_than_days"] or 0, r["scope"]["threads"]) for r in rows[2:])
    assert scopes == [(0, [s["p_open"]]), (1, [])]
    assert all(r["bytes"] > 0 and r["counts"] for r in rows[2:])


async def test_thread_list_filters_and_pages(client, hub: Hub, clock: FakeClock):
    a = await join(client, "a")
    await join(client, "b", secret=SECRET_B)
    old = [(await send(client, a, f"old {i}", to="b"))["thread"] for i in range(3)]
    clock.advance(10 * DAY)
    a = await join(client, "a")
    await join(client, "b", secret=SECRET_B)
    new = (await send(client, a, "new", to="b"))["thread"]

    async def ids(**params) -> list[str]:
        r = await client.get("/v1/admin/threads", params={"group": "default", **params},
                             headers=ADMIN)  # fmt: skip
        assert r.status_code == 200, r.text
        return [t["id"] for t in r.json()]

    assert (await ids())[0] == new and len(await ids()) == 4
    assert set(await ids(idle_days=5)) == set(old)
    first = await ids(idle_days=5, limit=2)
    rest = await ids(idle_days=5, limit=2, before=first[-1])
    assert len(first) == 2 and len(rest) == 1 and set(first + rest) == set(old)
    r = await client.get("/v1/admin/threads", params={"group": "default", "before": "t_nope"},
                         headers=ADMIN)  # fmt: skip
    assert_error(r, 404, "thread_not_found")


# failures after the commit


async def test_a_failure_after_the_commit_still_notifies_and_keeps_the_dump(
    client, hub: Hub, monkeypatch
):
    """Notify right after COMMIT, before the fallible rename and blob cleanup."""
    await _busy_group(client, hub)
    fresh = await join(client, "waiter", group="proj", secret=SECRET_B)
    task = asyncio.create_task(client.get(
        "/v1/inbox", params={"wait": "true", "timeout_s": 30}, headers=bearer(fresh)))  # fmt: skip
    while hub.notifier.waiter_count() < 1:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    real = archive_mod.os.replace

    def failing(src, dst):
        if str(src).endswith(".partial"):
            raise OSError("rename failed")
        real(src, dst)

    monkeypatch.setattr(archive_mod.os, "replace", failing)
    with pytest.raises(OSError):
        archive_mod.delete_group(hub, "proj", force=True, dump=True, dry_run=False)
    monkeypatch.setattr(archive_mod.os, "replace", real)
    assert hub.repo.get_group("proj") is None  # committed
    got = await asyncio.wait_for(task, 2)  # woken promptly anyway
    assert_error(got, 401, "session_ended")
    kept = [d for d in hub.config.archive_dir.iterdir() if d.name.endswith(".partial")]
    assert len(kept) == 1 and (kept[0] / "manifest.json").exists()  # the dump is kept


async def test_group_delete_takes_admin_as_human_idempotency_keys(client, hub: Hub):
    """Keys of sends made as a human are scoped `admin:<identity>`, not a session."""
    await _busy_group(client, hub)
    r = await client.post(
        "/v1/admin/messages", headers=ADMIN | {"Idempotency-Key": "k1"},
        json={"as": {"group": "proj", "name": "boss"}, "body": "keyed", "to": "dev"},
    )  # fmt: skip
    assert r.status_code == 200, r.text
    assert _count(hub, "SELECT count(*) FROM idempotency WHERE session_id LIKE 'admin:%'") == 1
    stats = (await client.get("/v1/admin/stats", params={"group": "proj"}, headers=ADMIN)).json()
    assert stats["tables"]["idempotency"] == 1
    r = await client.delete("/v1/admin/groups/proj", params={"force": True}, headers=ADMIN)
    out = r.json()
    assert out["counts"]["idempotency"] == 1
    assert _count(hub, "SELECT count(*) FROM idempotency") == 0
    rows = (Path(out["archive_dir"]) / "idempotency.jsonl").read_text().splitlines()
    assert [json.loads(x)["key"] for x in rows] == ["k1"]


@pytest.mark.parametrize("content", ["[]", "null", '"text"'])
async def test_a_manifest_that_is_not_an_object_is_reported(client, hub: Hub, content):
    """Valid JSON that isn't an object is a manifest_error row, not a crash."""
    bad = hub.config.archive_dir / "20250101T000000000Z-badbad.partial"
    bad.mkdir(parents=True)
    (bad / "manifest.json").write_text(content)
    rows = (await client.get("/v1/admin/archives", headers=ADMIN)).json()
    assert rows[0]["manifest_error"] == "ValueError" and rows[0]["partial"] is True
    r = await client.get("/v1/admin/stats", headers=ADMIN)
    assert r.status_code == 200 and r.json()["archives"][0]["name"] == bad.name


# orphan blobs


async def test_orphan_blobs_respect_references_and_the_grace_period(client, hub: Hub, clock):
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    used = (await put_blob(client, dev, b"used")).json()["blob_id"]
    t = (await send(client, dev, "with a ref", to="rev", refs=[used]))["thread"]
    loose = (await put_blob(client, dev, b"never sent")).json()["blob_id"]

    async def orphans() -> dict:
        return (await client.get("/v1/admin/blobs/orphans", headers=ADMIN)).json()

    assert (await orphans())["counts"] == {"blobs": 0, "files": 0}  # `loose` is in its grace
    clock.advance(hub.config.blob_orphan_grace_s + 1)
    r = await orphans()
    assert [b["id"] for b in r["blobs"]] == [loose]
    assert r["groups"] == [{"group": "default", "count": 1, "bytes": len(b"never sent")}]
    # once its message is gone (here: deleted with its thread), the used blob is an orphan too
    await _close(client, await join(client, "dev"), t)
    await _ok(client, threads=[t], dump=False)
    assert {b["id"] for b in (await orphans())["blobs"]} == {used, loose}


async def test_deleting_orphan_blobs_removes_rows_and_files(client, hub: Hub, clock):
    dev = await join(client, "dev")
    keep = (await put_blob(client, dev, b"keep")).json()["blob_id"]
    await join(client, "rev", secret=SECRET_B)
    await send(client, dev, "ref", to="rev", refs=[keep])
    gone = (await put_blob(client, dev, b"orphan bytes")).json()["blob_id"]
    clock.advance(hub.config.blob_orphan_grace_s + 1)
    gid = _gid(hub, "default")
    r = await client.delete("/v1/admin/blobs/orphans", params={"dry_run": True}, headers=ADMIN)
    assert r.json()["status"] == "dry_run" and r.json()["blob_bytes"] == len(b"orphan bytes")
    assert (hub.config.blob_dir / gid / gone).exists()
    r = (await client.delete("/v1/admin/blobs/orphans", headers=ADMIN)).json()
    assert r["status"] == "deleted" and r["written_to_disk"] is False
    assert not (hub.config.blob_dir / gid / gone).exists()
    assert (hub.config.blob_dir / gid / keep).exists()
    assert _count(hub, "SELECT count(*) FROM blobs") == 1
    ev = hub.repo.list_events(type="admin")[-1]["payload"]
    assert ev["action"] == "delete_orphan_blobs" and ev["ids"] == [gone]
    assert ev["bytes"] == len(b"orphan bytes")


async def test_a_send_that_refers_to_an_orphan_between_the_phases_means_retry(
    client, hub: Hub, clock, monkeypatch
):
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    blob = (await put_blob(client, dev, b"late")).json()["blob_id"]
    clock.advance(hub.config.blob_orphan_grace_s + 1)
    dev = await join(client, "dev")
    real, calls = archive_mod._orphans, []

    def orphans(h, c):
        calls.append(1)
        if len(calls) == 2:  # phase B, inside the write transaction: a send refers to it first
            dev_id = c.execute("SELECT id FROM identities WHERE name = 'dev'").fetchone()[0]
            t = hub.repo.create_thread(c, _gid(hub, "default"), dev_id, None)
            hub.repo.insert_message(c, thread_id=t, group_id=_gid(hub, "default"),
                                    from_identity=dev_id, to_identity=None, kind=None,
                                    body="now", refs=[blob])  # fmt: skip
        return real(h, c)

    monkeypatch.setattr(archive_mod, "_orphans", orphans)
    r = (await client.delete("/v1/admin/blobs/orphans", headers=ADMIN)).json()
    assert r["status"] == "retry"
    assert _count(hub, "SELECT count(*) FROM blobs WHERE id = ?", blob) == 1


def _age(path: Path, seconds: float) -> None:
    import os
    import time

    then = time.time() - seconds
    os.utime(path, (then, then))


async def test_a_failed_unlink_is_found_again_and_removed_later(
    client, hub: Hub, clock, monkeypatch
):
    """Rows go before files, so a file whose unlink failed has no row; the next run
    finds it in the store and removes it."""
    dev = await join(client, "dev")
    blob = (await put_blob(client, dev, b"stubborn")).json()["blob_id"]
    clock.advance(hub.config.blob_orphan_grace_s + 1)
    path = hub.config.blob_dir / _gid(hub, "default") / blob
    _age(path, hub.config.blob_orphan_grace_s + 1)
    rel = f"{_gid(hub, 'default')}/{blob}"
    real = archive_mod._unlink_in_store

    def failing(root, r):
        if r == rel:
            raise PermissionError("no")
        return real(root, r)

    monkeypatch.setattr(archive_mod, "_unlink_in_store", failing)
    r = (await client.delete("/v1/admin/blobs/orphans", headers=ADMIN)).json()
    assert r["status"] == "deleted" and r["unlink_failed"] == [rel]
    assert path.exists() and _count(hub, "SELECT count(*) FROM blobs") == 0
    monkeypatch.setattr(archive_mod, "_unlink_in_store", real)
    listed = (await client.get("/v1/admin/blobs/orphans", headers=ADMIN)).json()
    assert listed["counts"] == {"blobs": 0, "files": 1}
    assert listed["files"] == [f"{_gid(hub, 'default')}/{blob}"]
    assert listed["file_bytes"] == len(b"stubborn")
    r = (await client.delete("/v1/admin/blobs/orphans", headers=ADMIN)).json()
    assert r["status"] == "deleted" and "unlink_failed" not in r and not path.exists()
    ev = hub.repo.list_events(type="admin")[-1]["payload"]
    assert ev["files"] == listed["files"] and ev["file_bytes"] == len(b"stubborn")


async def test_files_left_by_a_deleted_group_are_found_but_fresh_files_are_not(client, hub):
    old_dir = hub.config.blob_dir / "g_deletedgroup"
    old_dir.mkdir(parents=True)
    (old_dir / "b_left").write_bytes(b"left behind")
    _age(old_dir / "b_left", hub.config.blob_orphan_grace_s + 5)
    fresh = hub.config.blob_dir / "g_deletedgroup" / "b_new"
    fresh.write_bytes(b"just written")  # e.g. an upload whose row is a moment away
    listed = (await client.get("/v1/admin/blobs/orphans", headers=ADMIN)).json()
    assert listed["files"] == ["g_deletedgroup/b_left"]
    r = (await client.delete("/v1/admin/blobs/orphans", headers=ADMIN)).json()
    assert r["status"] == "deleted" and fresh.exists() and not (old_dir / "b_left").exists()
    fresh.unlink()
    _age(old_dir, 0)
    (old_dir / "b_x").write_bytes(b"x")
    _age(old_dir / "b_x", hub.config.blob_orphan_grace_s + 5)
    await client.delete("/v1/admin/blobs/orphans", headers=ADMIN)
    assert not old_dir.exists()  # an emptied directory of a group that's gone is removed


async def test_a_stray_file_that_gains_its_row_between_the_phases_survives(
    client, hub: Hub, monkeypatch
):
    """An upload that resumes late registers its row (and a send refers to it)
    after the preview; the delete must notice and keep the file."""
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    gid = _gid(hub, "default")
    path = hub.config.blob_dir / gid / "b_late"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"late upload")
    _age(path, hub.config.blob_orphan_grace_s + 5)
    real = archive_mod._orphan_report

    def report_then_register(h, rows, files):
        out = real(h, rows, files)
        with hub.db.transaction() as c:
            dev_id = c.execute("SELECT id FROM identities WHERE name = 'dev'").fetchone()[0]
            c.execute("INSERT INTO blobs (id, group_id, sha256, mime, size, created_by, "
                      "created_at) VALUES ('b_late', ?, 'x', 'text/plain', 11, ?, ?)",
                      (gid, dev_id, hub.repo.now()))  # fmt: skip
        return out

    monkeypatch.setattr(archive_mod, "_orphan_report", report_then_register)
    r = (await client.delete("/v1/admin/blobs/orphans", headers=ADMIN)).json()
    assert r["status"] == "retry" and path.exists()
    monkeypatch.setattr(archive_mod, "_orphan_report", real)
    await send(client, dev, "uses it", to="rev", refs=["b_late"])
    r = (await client.delete("/v1/admin/blobs/orphans", headers=ADMIN)).json()
    assert r["counts"] == {"blobs": 0, "files": 0} and path.exists()


async def test_an_upload_whose_file_was_removed_fails_cleanly(client, hub: Hub, monkeypatch):
    """The other half of #4a: if the orphan delete removed the file first, the late upload
    must not register a row for a file that isn't there."""
    import os

    from agentbus.hub import blobs as blobs_mod

    dev = await join(client, "dev")
    monkeypatch.setattr(blobs_mod.os, "replace", lambda tmp, final: os.unlink(tmp))
    r = await put_blob(client, dev, b"vanishes")
    assert_error(r, 503, "blob_store_conflict")
    assert _count(hub, "SELECT count(*) FROM blobs") == 0


async def test_the_stray_file_scan_never_leaves_the_blob_store(client, hub: Hub, tmp_path):
    """A symlinked "group" directory (or file) must not lead the scan, or the
    unlink, outside BUS_BLOB_DIR."""
    import os

    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "unrelated-file"
    victim.write_bytes(b"not ours")
    _age(victim, hub.config.blob_orphan_grace_s + 5)
    hub.config.blob_dir.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, hub.config.blob_dir / "g_link")
    real_dir = hub.config.blob_dir / "g_real"
    real_dir.mkdir()
    os.symlink(victim, real_dir / "b_link")
    listed = (await client.get("/v1/admin/blobs/orphans", headers=ADMIN)).json()
    assert listed["files"] == []
    await client.delete("/v1/admin/blobs/orphans", headers=ADMIN)
    assert victim.exists()
    # and a directory swapped for a link after selection can't redirect the unlink
    with pytest.raises(OSError):
        archive_mod._unlink_in_store(hub.config.blob_dir, "g_link/unrelated-file")
    with pytest.raises(OSError):
        archive_mod._unlink_in_store(hub.config.blob_dir, "g_real/b_link")
    assert victim.exists()
