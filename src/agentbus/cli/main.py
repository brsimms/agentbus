"""`agentbus`: admin, viewing, and setup CLI. Talks to the hub over HTTP only."""

import json
import math
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Annotated, Any

import httpx
import typer

from agentbus.cli import install
from agentbus.cli import live as live_check
from agentbus.cli.install import claude_config_path, codex_config_path, desktop_config_path
from agentbus.proof import MIN_SECRET_CHARS, new_secret
from agentbus.shim import config as shim_config
from agentbus.url import seg

DEFAULT_URL = "http://127.0.0.1:8765"
DEFAULT_TIMEOUT_S = 600

app = typer.Typer(no_args_is_help=True, help=__doc__, add_completion=False)
hub_app = typer.Typer(no_args_is_help=True, help="Run the hub.")
groups_app = typer.Typer(
    no_args_is_help=True, help="List, create, lock, unlock, and delete groups."
)
agents_app = typer.Typer(no_args_is_help=True, help="List and manage identities.")
threads_app = typer.Typer(no_args_is_help=True, help="List and delete threads.")
archives_app = typer.Typer(no_args_is_help=True, help="The hub's archive directories.")
blobs_app = typer.Typer(no_args_is_help=True, help="Blobs nothing refers to any more.")
sessions_app = typer.Typer(no_args_is_help=True, help="Manage sessions.")
secret_app = typer.Typer(no_args_is_help=True, help="Installation secrets.")
setup_app = typer.Typer(no_args_is_help=True, help="Connect an agent client to the bus.")
for sub, name in [
    (hub_app, "hub"), (groups_app, "groups"), (agents_app, "agents"), (threads_app, "threads"),
    (sessions_app, "sessions"), (secret_app, "secret"), (setup_app, "setup"),
    (archives_app, "archives"), (blobs_app, "blobs"),
]:  # fmt: skip
    app.add_typer(sub, name=name)


class State:
    url: str = DEFAULT_URL
    url_given: bool = False  # --url or BUS_URL set explicitly (setup then uses it)
    token: str | None = None
    as_json: bool = False


state = State()


def make_http(url: str) -> httpx.Client:
    """Overridden in tests to point at an in-process hub."""
    return httpx.Client(base_url=url, timeout=30)


@app.callback()
def main_options(
    url: Annotated[
        str | None, typer.Option(envvar="BUS_URL", help=f"Hub URL [default: {DEFAULT_URL}].")
    ] = None,
    token: Annotated[
        str | None, typer.Option(envvar="ADMIN_TOKEN", help="Admin token.", show_default=False)
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print raw JSON.")] = False,
) -> None:
    state.url = (url or DEFAULT_URL).rstrip("/")
    state.url_given = url is not None
    state.token, state.as_json = token, as_json


def fail(message: str, code: int = 1) -> None:
    typer.echo(f"agentbus: {message}", err=True)
    raise typer.Exit(code)


def _seg(value: str, what: str) -> str:
    try:
        return seg(value)
    except ValueError:
        fail(f"invalid {what} {value!r}")
        raise AssertionError("unreachable") from None


def call(method: str, path: str, **kw: Any) -> httpx.Response:
    if not state.token:
        fail("ADMIN_TOKEN is not set (export it, or pass --token)")
    headers = {"Authorization": f"Bearer {state.token}", **kw.pop("headers", {})}
    if "params" in kw:
        kw["params"] = {k: v for k, v in kw["params"].items() if v is not None}
    try:
        with make_http(state.url) as http:
            r = http.request(method, path, headers=headers, **kw)
    except httpx.TransportError as e:
        fail(f"cannot reach the hub at {state.url} ({type(e).__name__}); is it running?")
    if r.status_code >= 400:
        try:
            body = r.json()
            detail = f": {body.get('detail')}" if body.get("detail") else ""
            fail(f"{r.status_code} {body.get('error')}{detail}")
        except ValueError:
            fail(f"{r.status_code} {r.text[:200]}")
    return r


def show(data: Any, rows: list[list[str]] | None = None, headers: list[str] | None = None) -> None:
    if state.as_json or rows is None:
        typer.echo(json.dumps(data, indent=2))
        return
    if not rows:
        typer.echo("(none)")
        return
    table = [headers or [], *rows]
    widths = [max(len(str(r[i])) for r in table) for i in range(len(table[0]))]
    for i, r in enumerate(table):
        typer.echo("  ".join(str(v).ljust(w) for v, w in zip(r, widths, strict=True)).rstrip())
        if i == 0 and headers:
            typer.echo("  ".join("-" * w for w in widths))


def render_messages(messages: list[dict]) -> None:
    for m in messages:
        to = f" → {m['to']}" if m.get("to") else ""
        kind = f" ({m['kind']})" if m.get("kind") else ""
        typer.echo(f"[{m['created_at']}] {m['from']}{to}{kind}  {m['thread']} {m['id']}")
        for line in m["body"].splitlines() or [""]:
            typer.echo(f"    {line}")
        if m.get("refs"):
            typer.echo(f"    refs: {', '.join(m['refs'])}")
        typer.echo()


# hub


@hub_app.command("serve")
def hub_serve(
    host: Annotated[str | None, typer.Option(help="Bind address (BUS_HOST).")] = None,
    port: Annotated[int | None, typer.Option(help="Port (BUS_PORT).")] = None,
    db: Annotated[Path | None, typer.Option(help="Database file (BUS_DB_PATH).")] = None,
) -> None:
    """Run the hub in the foreground (same as `agentbus-hub`)."""
    for key, value in (("BUS_HOST", host), ("BUS_PORT", port), ("BUS_DB_PATH", db)):
        if value is not None:
            os.environ[key] = str(value)
    from agentbus.hub.app import main as hub_main

    hub_main()


# groups


def _groups_table(groups: list[dict]) -> None:
    def row(g: dict) -> list[str]:
        out = [g["name"], "locked" if g["locked"] else "open", g["created_at"]]
        if "agents_total" not in g:  # create/lock/unlock answers with the group alone
            return [*out, "", "", "", "", ""]
        return [
            *out,
            f"{g['agents_active']}/{g['agents_total']}",
            f"{g['threads_open']}/{g['threads_closed']}",
            str(g["messages"]),
            f"{g['blobs']} ({_human_bytes(g['blob_bytes'])})",
            g["last_activity"] or "",
        ]

    show(
        groups,
        [row(g) for g in groups],
        ["GROUP", "STATE", "CREATED", "AGENTS ACT/ALL", "THREADS OPEN/CLOSED", "MSGS", "BLOBS",
         "LAST ACTIVITY"],
    )  # fmt: skip


@groups_app.command("list")
def groups_list() -> None:
    _groups_table(call("GET", "/v1/admin/groups").json())


@groups_app.command("create")
def groups_create(name: str, locked: bool = False) -> None:
    _groups_table([call("POST", "/v1/admin/groups", json={"name": name, "locked": locked}).json()])


@groups_app.command("lock")
def groups_lock(name: str) -> None:
    _groups_table([call("POST", f"/v1/admin/groups/{_seg(name, 'group')}/lock").json()])


@groups_app.command("unlock")
def groups_unlock(name: str) -> None:
    _groups_table([call("POST", f"/v1/admin/groups/{_seg(name, 'group')}/unlock").json()])


# agents


@agents_app.command("list")
def agents_list(group: Annotated[str | None, typer.Option()] = None) -> None:
    agents = call("GET", "/v1/admin/agents", params={"group": group}).json()
    show(
        agents,
        [
            [
                a["group"],
                a["name"],
                a["origin"],
                "active" if a["active"] else "-",
                "read-only" if a["read_only"] else "",
                "released" if a["released"] else "",
                a.get("push") or "",
                "waiting" if a.get("listening") else "",
                a["last_seen"] or "",
                a.get("last_call") or "",
            ]
            for a in agents
        ],
        [
            "GROUP",
            "NAME",
            "ORIGIN",
            "ACTIVE",
            "RO",
            "RELEASED",
            "PUSH",
            "LISTENING",
            "LAST SEEN",
            "LAST CALL",
        ],
    )


@agents_app.command("release")
def agents_release(group: str, name: str) -> None:
    """Reset the credential; the next join (from any installation) rebinds the same identity."""
    call("POST", f"/v1/admin/identities/{_seg(group, 'group')}/{_seg(name, 'agent')}/release")
    typer.echo(f"released {group}/{name}")


@agents_app.command("retire")
def agents_retire(group: str, name: str) -> None:
    """End the identity and free the name for a new, unrelated one."""
    call("POST", f"/v1/admin/identities/{_seg(group, 'group')}/{_seg(name, 'agent')}/retire")
    typer.echo(f"retired {group}/{name}")


@agents_app.command("read-only")
def agents_read_only(
    group: str, name: str, on: Annotated[bool, typer.Option("--on/--off")] = True
) -> None:
    call(
        "POST",
        f"/v1/admin/identities/{_seg(group, 'group')}/{_seg(name, 'agent')}/read-only",
        json={"read_only": on},
    )
    typer.echo(f"{group}/{name} read-only: {'on' if on else 'off'}")


@agents_app.command("inbox")
def agents_inbox(group: str, name: str) -> None:
    """Messages NAME hasn't acked yet (read-only view; leases nothing)."""
    data = call("GET", f"/v1/admin/inbox-of/{_seg(group, 'group')}/{_seg(name, 'agent')}").json()
    if state.as_json:
        show(data)
        return
    typer.echo(f"{data['count']} pending for {group}/{name}\n")
    for m in data["messages"]:
        m["kind"] = (m["kind"] + ", " if m["kind"] else "") + (
            "leased" if m["leased"] else "unread"
        )
    render_messages(data["messages"])


# sessions


@sessions_app.command("revoke")
def sessions_revoke(session_id: str) -> None:
    call("POST", f"/v1/admin/sessions/{_seg(session_id, 'session_id')}/revoke")
    typer.echo(f"revoked {session_id}")


# threads, history, export, search, events


@threads_app.command("list")
def threads_list(
    group: Annotated[str, typer.Option()],
    status: Annotated[str | None, typer.Option()] = None,
    idle_days: Annotated[
        float | None, typer.Option("--idle-days", help="No activity for this many days.")
    ] = None,
    limit: Annotated[int | None, typer.Option(min=1, max=1000)] = None,
) -> None:
    params = {"group": group, "status": status, "idle_days": idle_days, "limit": limit}
    threads = call("GET", "/v1/admin/threads", params=params).json()
    show(
        threads,
        [
            [
                t["id"],
                t["status"],
                str(t["message_count"]),
                ", ".join(t["participants"]),
                t["last_activity"],
                t["title"] or "",
            ]
            for t in threads
        ],
        ["THREAD", "STATUS", "MSGS", "PARTICIPANTS", "LAST ACTIVITY", "TITLE"],
    )


@app.command()
def history(thread: str, last_n: Annotated[int, typer.Option("--last-n")] = 20) -> None:
    """The latest messages in a thread."""
    data = call("GET", "/v1/admin/history", params={"thread": thread, "last_n": last_n}).json()
    if state.as_json:
        show(data)
        return
    if data["has_more"]:
        typer.echo("(older messages exist)\n")
    render_messages(data["messages"])


@app.command()
def export(
    thread: str,
    format: Annotated[str, typer.Option("--format", help="md or json")] = "md",
    inline_blobs: Annotated[bool, typer.Option("--inline-blobs")] = False,
    events: Annotated[bool, typer.Option("--events")] = False,
    output: Annotated[Path | None, typer.Option("-o", "--output")] = None,
) -> None:
    """Render a thread transcript (e.g. to hand to a reviewing agent)."""
    r = call(
        "GET",
        f"/v1/admin/export/thread/{_seg(thread, 'thread')}",
        params={
            "format": format,
            "inline_blobs": str(inline_blobs).lower(),
            "events": str(events).lower(),
        },
    )
    text = json.dumps(r.json(), indent=2) + "\n" if format == "json" else r.text
    if output:
        output.write_text(text)
        typer.echo(f"wrote {output}")
    else:
        typer.echo(text, nl=False)


@app.command()
def search(
    q: str,
    group: Annotated[str, typer.Option()],
    thread: Annotated[str | None, typer.Option()] = None,
    agent: Annotated[str | None, typer.Option()] = None,
    last_n: Annotated[int, typer.Option("--last-n")] = 20,
    raw: Annotated[bool, typer.Option(help="Pass FTS5 query syntax through.")] = False,
) -> None:
    """Full-text search over message bodies in a group (phrase match by default)."""
    data = call(
        "GET",
        "/v1/admin/search",
        params={
            "group": group, "q": q, "thread": thread, "agent": agent, "last_n": last_n,
            "raw": str(raw).lower(),
        },
    ).json()  # fmt: skip
    if state.as_json:
        show(data)
        return
    for r in data["results"]:
        m = r["message"]
        typer.echo(
            f"[{m['created_at']}] {m['from']}  {m['thread']} {m['id']}\n    {r['snippet']}\n"
        )
    if not data["results"]:
        typer.echo("(no matches)")


@app.command()
def events(
    group: Annotated[str | None, typer.Option()] = None,
    thread: Annotated[str | None, typer.Option()] = None,
    agent: Annotated[str | None, typer.Option()] = None,
    type: Annotated[str | None, typer.Option("--type")] = None,
    last_n: Annotated[int, typer.Option("--last-n")] = 50,
) -> None:
    """Recent events (all groups unless --group or --thread)."""
    data = call(
        "GET",
        "/v1/admin/events",
        params={"group": group, "thread": thread, "agent": agent, "type": type, "last_n": last_n},
    ).json()
    if state.as_json:
        show(data)
        return
    for e in data["events"]:
        extra = " ".join(f"{k}={v}" for k, v in e["payload"].items())
        where = f" {e['thread']}" if e["thread"] else ""
        typer.echo(
            f"{e['ts']}  {e['group'] or '-':<10} {e['type']:<18} {e['agent'] or '-':<12}"
            f"{where}  {extra}".rstrip()
        )


@app.command()
def post(
    message: str,
    group: Annotated[str, typer.Option()],
    as_: Annotated[str, typer.Option("--as", help="Human identity to post as.")] = "human",
    to: Annotated[str | None, typer.Option()] = None,
    thread: Annotated[str | None, typer.Option()] = None,
    kind: Annotated[str | None, typer.Option()] = None,
    title: Annotated[str | None, typer.Option(help="Title for a new thread.")] = None,
    queue: Annotated[
        bool, typer.Option("--queue", help="If --to is offline, leave it for its next session.")
    ] = False,
) -> None:
    """Post as a human, e.g. to unstick a thread."""
    payload: dict[str, Any] = {"as": {"group": group, "name": as_}, "body": message}
    for k, v in (("to", to), ("thread", thread), ("kind", kind), ("title", title)):
        if v is not None:
            payload[k] = v
    if queue:
        payload["queue"] = True
    r = call("POST", "/v1/admin/messages", json=payload).json()
    show(r, [[r["message_id"], r["thread"]]], ["MESSAGE", "THREAD"])


# data management


def _human_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


@app.command()
def stats() -> None:
    """Row counts, sizes, the event span, archives, and delivery health."""
    r = call("GET", "/v1/admin/stats").json()
    if state.as_json:
        show(r)
        return
    b = r["bytes"]
    typer.echo(f"schema v{r['schema_version']}; events {r['events']['oldest']} .. "
               f"{r['events']['newest']}")  # fmt: skip
    typer.echo(f"database {_human_bytes(b['db'])} (+ WAL {_human_bytes(b['wal'])}), "
               f"blobs {_human_bytes(b['blobs'])}")  # fmt: skip
    if "db_connections" in r:  # older hubs don't report it
        typer.echo(f"{r['db_connections']} open database connections")
    show(r, [[t, str(n)] for t, n in r["tables"].items()], ["TABLE", "ROWS"])
    d = r["deliveries"]
    typer.echo(
        f"deliveries: {d['acked']} acked, {d['cancelled']} cancelled, {d['leased']} leased, "
        f"{d['expired']} expired; {d['redelivered_messages']} messages redelivered, "
        f"{d['late_acks']} late acks"
    )
    for a in r["archives"]:
        flag = "  PARTIAL: check before deleting" if a["partial"] else ""
        typer.echo(f"archive {a['name']} ({_human_bytes(a['bytes'])}){flag}")


def _render_removal(r: dict) -> None:
    """A preview or result of an archive, delete or group delete."""
    if state.as_json:
        show(r)
        return
    dump = r.get("dump", True)
    verb = {
        "dry_run": "would move" if dump else "would delete",
        "archived": "moved",
        "deleted": "deleted",
        "retry": "would have moved" if dump else "would have deleted",
        "nothing_to_archive": "found nothing to move",
    }[r["status"]]
    counts = ", ".join(f"{n} {t}" for t, n in r["counts"].items() if n)
    scope = r.get("scope") or {}
    where = (
        f"orphan blobs (older than {r['grace_s']}s)" if "grace_s" in r
        else f"group {scope['group']} (all of it)" if scope.get("whole_group")
        else f"{len(scope['threads'])} named thread(s)" if scope.get("threads")
        else f"cutoff {r['cutoff']}" + (f", group {scope['group']}" if scope.get("group") else "")
    )  # fmt: skip
    typer.echo(f"{where}: {verb} {counts or 'nothing'}")
    for t in r.get("threads", []):
        typer.echo(f"  {t['id']}  {t['status']:<6} {t['last_activity'][:10]}  "
                   f"{t['message_count']:>4} msgs  {t['title'] or ''}".rstrip())  # fmt: skip
    if r.get("threads_truncated"):
        typer.echo("  ... and more")
    if r.get("archive_dir"):
        typer.echo(f"archive: {r['archive_dir']}")
    if r["status"] == "deleted":
        typer.echo("nothing was written to disk")
    if failed := r.get("unlink_failed"):
        typer.echo(f"warning: {len(failed)} file(s) couldn't be removed; the next run finds them "
                   "again as stray files: " + ", ".join(failed[:10]))  # fmt: skip
    if r["status"] == "retry":
        typer.echo("something changed meanwhile (a thread reopened, a message arrived, an agent "
                   "read); nothing was removed. Preview again.")  # fmt: skip
    blocked = r.get("blocked_by")
    if blocked and (blocked["active_agents"] or blocked["open_threads"]):
        typer.echo(f"in use: active agents {', '.join(blocked['active_agents']) or 'none'}; "
                   f"{blocked['open_threads']} open thread(s) (needs --force)")  # fmt: skip
    if r.get("blob_bytes"):
        typer.echo(f"blobs: {_human_bytes(r['blob_bytes'])}"
                   + (" (copied into the archive)" if dump else " (deleted)"))  # fmt: skip
    for name, n in r.get("unread_in_selected_threads", {}).items():
        typer.echo(f"note: {n} unread message(s) for {name} in the threads that go")
    if r.get("live_leases"):
        typer.echo(f"note: {r['live_leases']} delivery(ies) in flight: an agent is reading "
                   "these right now, so this may need to be repeated")  # fmt: skip
    if r.get("skipped_open_threads"):
        typer.echo("note: open, so skipped (use --include-open): "
                   + ", ".join(r["skipped_open_threads"]))  # fmt: skip
    if r.get("idle_open_threads"):
        typer.echo(f"note: {r['idle_open_threads']} open thread(s) idle since before the cutoff "
                   "stay (close them to archive them)")  # fmt: skip
    if r.get("unreferenced_blobs"):
        typer.echo(f"note: {len(r['unreferenced_blobs'])} blob(s) no longer referenced (kept): "
                   + ", ".join(r["unreferenced_blobs"][:10]))  # fmt: skip


def _two_step(run: Any, *, dry_run: bool, yes: bool, risky: bool, what: str) -> None:
    """Preview, ask, then run. Without a terminal it runs directly, as before, except
    that anything that deletes without a dump, takes open threads, or deletes a group needs
    --yes."""
    if dry_run:
        _render_removal(run(True))
        return
    if _interactive() and not yes and not state.as_json:
        preview = run(True)
        _render_removal(preview)
        if not any(preview["counts"].values()):
            return
        if not typer.confirm(f"\n{what}?", default=False):
            typer.echo("nothing changed")
            return
    elif risky and not yes:
        fail(f"{what}: this removes data without asking; pass --yes (or run it in a terminal)")
    r = run(False)
    _render_removal(r)
    if r["status"] == "retry" or r.get("unlink_failed"):
        raise typer.Exit(1)


@app.command("archive")
def archive_cmd(
    older_than: Annotated[float | None, typer.Option("--older-than", help="Age in days.")] = None,
    group: Annotated[str | None, typer.Option(help="Only this group.")] = None,
    thread: Annotated[
        list[str] | None, typer.Option("--thread", help="Exactly this thread (repeatable).")
    ] = None,
    include_open: Annotated[
        bool, typer.Option("--include-open", help="Also open threads (needs --group/--thread).")
    ] = False,
    no_dump: Annotated[
        bool, typer.Option("--no-dump", help="Delete without writing the archive files.")
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Report only; change nothing.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Don't ask.")] = False,
) -> None:
    """Move old events, ended sessions, and closed idle threads out of the database into JSONL
    files (BUS_ARCHIVE_DIR on the hub), for the whole hub, one --group, or named --thread(s).
    Nothing is deleted without being archived first, unless --no-dump."""
    body = {"older_than_days": older_than, "group": group, "threads": thread or None,
            "include_open": include_open, "dump": not no_dump}  # fmt: skip
    _two_step(
        lambda dry: call("POST", "/v1/admin/archive", json=body | {"dry_run": dry}).json(),
        dry_run=dry_run, yes=yes, risky=no_dump or include_open,
        what="Delete these rows" if no_dump else "Archive these rows",
    )  # fmt: skip


@threads_app.command("delete")
def threads_delete(
    threads: Annotated[list[str], typer.Argument(help="Thread ids.")],
    include_open: Annotated[bool, typer.Option("--include-open")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Don't ask.")] = False,
) -> None:
    """Delete threads without archiving them (`archive --thread ... --no-dump`)."""
    body = {"threads": threads, "include_open": include_open, "dump": False}
    _two_step(
        lambda dry: call("POST", "/v1/admin/archive", json=body | {"dry_run": dry}).json(),
        dry_run=dry_run, yes=yes, risky=True, what="Delete these threads",
    )  # fmt: skip


@groups_app.command("delete")
def groups_delete(
    name: str,
    force: Annotated[
        bool, typer.Option("--force", help="Even with active agents or open threads.")
    ] = False,
    no_dump: Annotated[
        bool, typer.Option("--no-dump", help="Delete without writing the archive files.")
    ] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Don't ask.")] = False,
) -> None:
    """Archive (or with --no-dump, delete) everything in a group, then the group. Refused while
    it has active agents or open threads, unless --force; better: lock it, end its sessions,
    then delete."""
    encoded = _seg(name, "group")
    params = {"force": force, "dump": not no_dump}
    _two_step(
        lambda dry: call(
            "DELETE", f"/v1/admin/groups/{encoded}", params=params | {"dry_run": dry}
        ).json(),
        dry_run=dry_run, yes=yes, risky=True, what=f"Delete group {name}",
    )  # fmt: skip


@blobs_app.command("orphans")
def blobs_orphans() -> None:
    """Blobs no remaining message in their group refers to (e.g. after an archive), older than
    BLOB_ORPHAN_GRACE_S. Read-only."""
    r = call("GET", "/v1/admin/blobs/orphans").json()
    if state.as_json:
        show(r)
        return
    show(r, [[g["group"], str(g["count"]), _human_bytes(g["bytes"])] for g in r["groups"]],
         ["GROUP", "ORPHANS", "SIZE"])  # fmt: skip
    typer.echo(f"total: {r['counts']['blobs']} blob(s), {_human_bytes(r['blob_bytes'])}")
    if r["counts"]["files"]:
        typer.echo(f"stray files (in the blob store, no blob): {r['counts']['files']}, "
                   f"{_human_bytes(r['file_bytes'])}: " + ", ".join(r["files"][:10]))  # fmt: skip


@blobs_app.command("delete-orphans")
def blobs_delete_orphans(
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Don't ask.")] = False,
) -> None:
    """Delete the orphan blobs (rows and files). Not archived; the event log keeps their ids."""
    _two_step(
        lambda dry: call("DELETE", "/v1/admin/blobs/orphans", params={"dry_run": dry}).json(),
        dry_run=dry_run, yes=yes, risky=True, what="Delete these blobs",
    )  # fmt: skip


@archives_app.command("list")
def archives_list() -> None:
    """The archive directories on the hub and what each holds. Read-only."""
    rows = call("GET", "/v1/admin/archives").json()
    show(
        rows,
        [[a["name"], a["action"] or "?", _scope_text(a["scope"]),
          ", ".join(f"{n} {t}" for t, n in (a["counts"] or {}).items() if n),
          _human_bytes(a["bytes"]), "PARTIAL" if a["partial"] else ""] for a in rows],
        ["ARCHIVE", "ACTION", "SCOPE", "ROWS", "SIZE", ""],
    )  # fmt: skip


def _scope_text(scope: dict | None) -> str:
    if not scope:
        return "?"
    if scope.get("whole_group"):
        return f"group {scope['group']}"
    if scope.get("threads"):
        return f"{len(scope['threads'])} thread(s)"
    days = scope.get("older_than_days")
    age = f">{days:g}d" if days else "by age"
    return f"{age} {scope['group']}" if scope.get("group") else f"{age}, all groups"


# secrets and client setup


@secret_app.command("new")
def secret_new() -> None:
    """Print a new installation secret (BUS_SECRET)."""
    typer.echo(new_secret())


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _finish(report: install.Report, apply: bool) -> None:
    typer.echo(report.render())
    if not apply and any(mark == "todo" for mark, _ in report.lines):
        typer.echo("\n(dry run: nothing changed; run without --dry-run to apply)")
    if report.failed:
        raise typer.Exit(1)


NameOpt = Annotated[str, typer.Option(help="MCP server name.")]
SecretOpt = Annotated[
    str | None,
    typer.Option(help="Use this BUS_SECRET (default: keep the installation's, else a new one)."),
]
TimeoutOpt = Annotated[
    int | None,
    typer.Option(
        "--timeout",
        min=1,
        help=f"Client tool timeout, s (default: keep, else {DEFAULT_TIMEOUT_S}).",
    ),
]
DryRunOpt = Annotated[
    bool, typer.Option("--dry-run", help="Show what would change; change nothing.")
]
InstallOpt = Annotated[bool, typer.Option("--install", hidden=True, help="(now the default)")]


def _push_opt(help_text: str):
    return Annotated[bool | None, typer.Option("--push/--no-push", help=help_text)]


@setup_app.command("claude")
def setup_claude(
    secret: SecretOpt = None,
    name: NameOpt = "bus",
    timeout_s: TimeoutOpt = None,
    push: _push_opt(
        "Notifications via the claude-bus launcher (default: on for a fresh install)."
    ) = None,
    launcher: Annotated[
        Path, typer.Option(help="Where the claude-bus launcher goes.")
    ] = install.DEFAULT_LAUNCHER,
    dry_run: DryRunOpt = False,
    install_: InstallOpt = False,
) -> None:
    """Connect Claude Code, or repair its connection. Safe to re-run: it changes only what
    differs from a working installation and keeps the existing secret and settings."""
    report = install.setup_claude(
        name=name, url=state.url if state.url_given else None, secret=secret,
        timeout_s=timeout_s, push=push, launcher=launcher, apply=not dry_run,
    )  # fmt: skip
    _finish(report, not dry_run)


@setup_app.command("codex")
def setup_codex(
    secret: SecretOpt = None,
    name: NameOpt = "bus",
    timeout_s: TimeoutOpt = None,
    push: _push_opt("Notifications via codex queue (default: on for a fresh install).") = None,
    dry_run: DryRunOpt = False,
    install_: InstallOpt = False,
) -> None:
    """Connect Codex, or repair its connection. Safe to re-run: it changes only what differs
    from a working installation and keeps the existing secret and settings."""
    report = install.setup_codex(
        name=name, url=state.url if state.url_given else None, secret=secret,
        timeout_s=timeout_s, push=push, apply=not dry_run,
    )  # fmt: skip
    _finish(report, not dry_run)


@setup_app.command("desktop")
def setup_desktop(
    file_roots: Annotated[
        str | None,
        typer.Option(
            "--file-roots",
            help="Directories (`:`-separated) the bus file tools may read and write. Required "
            "on the first install; then kept.",
        ),
    ] = None,
    secret: SecretOpt = None,
    name: NameOpt = "bus",
    timeout_s: Annotated[
        int | None,
        typer.Option(
            "--timeout",
            min=1,
            help=f"Client tool timeout, s (default: keep, else {install.DESKTOP_TIMEOUT_S}; "
            "Desktop's own timeout is unverified).",
        ),
    ] = None,
    push: Annotated[bool, typer.Option("--push", hidden=True)] = False,
    dry_run: DryRunOpt = False,
) -> None:
    """Connect Claude Desktop, or repair its connection. No notifications. Safe to re-run: it
    changes only what differs and keeps the existing secret and settings."""
    if push:
        fail("Claude Desktop has no notification mechanism, so --push isn't available; ask it to "
             "`read` the bus instead")  # fmt: skip
    report = install.setup_desktop(
        name=name, url=state.url if state.url_given else None, secret=secret,
        timeout_s=timeout_s, file_roots=file_roots, apply=not dry_run,
    )  # fmt: skip
    _finish(report, not dry_run)


@setup_app.command("antigravity")
def setup_antigravity(
    file_roots: Annotated[
        str | None,
        typer.Option(
            "--file-roots",
            help="Directories (`:`-separated) the bus file tools may read and write (default: "
            "the directory `agy` is started in). Kept once set.",
        ),
    ] = None,
    secret: SecretOpt = None,
    name: NameOpt = "bus",
    timeout_s: TimeoutOpt = None,
    push: Annotated[bool, typer.Option("--push", hidden=True)] = False,
    dry_run: DryRunOpt = False,
) -> None:
    """Connect the Antigravity CLI (`agy`) by installing an agentbus plugin, or repair it. No
    notifications. Safe to re-run: it changes only what differs and keeps the existing secret
    and settings."""
    if push:
        fail("agentbus can't wake an Antigravity session within Antigravity's terms, so --push "
             "isn't available; agents wait for replies with `read(wait=true)`")  # fmt: skip
    report = install.setup_antigravity(
        name=name, url=state.url if state.url_given else None, secret=secret,
        timeout_s=timeout_s, file_roots=file_roots, apply=not dry_run,
    )  # fmt: skip
    _finish(report, not dry_run)


@app.command()
def uninstall(
    clients: Annotated[
        list[str] | None,
        typer.Argument(help="claude, codex, desktop and/or antigravity (default: all)."),
    ] = None,
    name: NameOpt = "bus",
    launcher: Annotated[
        Path, typer.Option(help="The claude-bus launcher.")
    ] = install.DEFAULT_LAUNCHER,
    forget_secret: Annotated[
        bool,
        typer.Option(
            "--forget-secret",
            help="Also delete the saved installation state, including its secret (a reinstall "
            "then can't resume names claimed with it).",
        ),
    ] = False,
    dry_run: DryRunOpt = False,
) -> None:
    """Disconnect Claude Code, Codex, Claude Desktop and/or the Antigravity CLI from the bus.
    Leaves the hub, its data and the admin token alone."""
    chosen = clients or list(install.CLIENTS)
    if bad := [c for c in chosen if c not in install.CLIENTS]:
        fail(f"unknown client(s) {', '.join(bad)}; use claude, codex, desktop and/or antigravity")
    report = install.Report()
    if problem := install.check_server_name(name):
        report.error(problem)
        _finish(report, not dry_run)
    for client in chosen:
        if client == "claude":
            part = install.uninstall_claude(name=name, launcher=launcher, apply=not dry_run)
        elif client == "codex":
            part = install.uninstall_codex(name=name, apply=not dry_run)
        elif client == "antigravity":
            part = install.uninstall_antigravity(name=name, apply=not dry_run)
        else:
            part = install.uninstall_desktop(name=name, apply=not dry_run)
        report.lines += part.lines
        report.notes += part.notes
        if forget_secret:
            install.forget_state(client, not dry_run, report)
    if not forget_secret:
        report.notes.append(
            "The saved installation state (secret and settings) stays in ~/.agentbus/clients/, so "
            "a later setup restores it and resumes the same agent names (--forget-secret deletes "
            "it). The hub, its database and the admin token are untouched."
        )
    report.notes.append("Restart running agent sessions for the change to take effect.")
    _finish(report, not dry_run)


# doctor


def _mark(ok: bool | None) -> str:
    return {True: "ok  ", False: "FAIL", None: "warn"}[ok]


def _positive(value: Any) -> float | None:
    """A positive finite number, or None (what the shim and clients accept)."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _check_client(
    label: str, env: Any, tool_timeout_s: float | None, *, desktop: bool = False
) -> list:
    out: list[tuple[bool | None, str]] = []
    if not isinstance(env, dict):
        return [(False, f"{label}: env is not a table/object")]
    if env.get("BUS_URL", DEFAULT_URL).rstrip("/") != state.url:
        out.append((False, f"{label}: BUS_URL is {env.get('BUS_URL')!r}, hub is {state.url}"))
    if env.get("BUS_SECRET_FILE") and not env.get("BUS_SECRET"):
        try:  # the shim's own reading and checks, so this reports what it would refuse
            from_file = shim_config.secret_from_file(str(env["BUS_SECRET_FILE"]))
        except shim_config.ConfigError as e:
            out.append((False, f"{label}: {e}"))
        else:
            if len(from_file) < MIN_SECRET_CHARS:
                out.append((False, f"{label}: the secret in BUS_SECRET_FILE is shorter than "
                            f"{MIN_SECRET_CHARS}"))  # fmt: skip
    elif len(env.get("BUS_SECRET", "")) < MIN_SECRET_CHARS:
        out.append((False, f"{label}: BUS_SECRET missing or shorter than {MIN_SECRET_CHARS}"))
    client_t = _positive(env.get("BUS_CLIENT_TIMEOUT_S", 60))
    if client_t is None:
        out.append(
            (
                False,
                f"{label}: BUS_CLIENT_TIMEOUT_S={env.get('BUS_CLIENT_TIMEOUT_S')!r} is not a "
                "positive number; the shim will refuse to start",
            )
        )
        return out
    if tool_timeout_s is not None and client_t > tool_timeout_s:
        out.append(
            (
                False,
                f"{label}: BUS_CLIENT_TIMEOUT_S={client_t:g} exceeds the client's tool timeout "
                f"{tool_timeout_s:g}s; waits can outlive the call and lose messages",
            )
        )
    if desktop:
        # Not a problem to fix: 60 is the deliberate default until Desktop's own timeout has been
        # verified.
        out.append(
            (
                None,
                f"{label}: Claude Desktop's tool timeout is unverified; waits are capped at "
                f"{max(1, client_t - 15):g}s (BUS_CLIENT_TIMEOUT_S={client_t:g})",
            )
        )
    elif client_t < 120:
        out.append(
            (
                None,
                f"{label}: BUS_CLIENT_TIMEOUT_S={client_t:g} caps each wait at "
                f"{max(1, client_t - 15):g}s; agents waiting on long work will time out often "
                f"(use {DEFAULT_TIMEOUT_S} with a matching client timeout)",
            )
        )
    # File roots are checked and reported independently of everything below.
    roots = env.get("BUS_FILE_ROOTS")
    roots_from = str(env.get("BUS_FILE_ROOTS_FROM") or "cwd").strip().lower()  # as the shim
    if roots_from not in ("cwd", "pwd"):
        out.append((False, f"{label}: BUS_FILE_ROOTS_FROM={env.get('BUS_FILE_ROOTS_FROM')!r} "
                    "is not cwd or pwd; the shim will refuse to start"))  # fmt: skip
    elif roots is not None and not any(r.strip() for r in str(roots).split(os.pathsep)):
        out.append((False, f"{label}: BUS_FILE_ROOTS is empty; the shim will refuse to start"))
    elif roots is None and desktop:
        out.append((False, f"{label}: BUS_FILE_ROOTS is unset; a desktop app has no start "
                    "directory (`agentbus setup desktop --file-roots DIR`)"))  # fmt: skip
    else:
        where = str(roots) if roots else "the directory the client is started in"
        if not roots and roots_from == "pwd":
            where += " (its $PWD; none if it wasn't started from a shell)"
        out.append((True, f"{label}: file roots: {where}"))
    problems = [x for x in out if x[0] is False or (x[0] is None and not desktop)]
    push = env.get("BUS_PUSH", "off") or "off"
    if push == "claude":
        out.append(
            (
                None,
                f"{label}: BUS_PUSH=claude in the MCP config turns notifications on for plain "
                "`claude` launches too, which silently drop them; remove it and start with the "
                "claude-bus launcher (`agentbus setup claude --push`)",
            )
        )
        return out
    if push not in ("off", "claude", "codex"):
        out.append(
            (False, f"{label}: BUS_PUSH={push!r} is not off/claude/codex; the shim won't start")
        )
        return out
    if not problems:
        notes = f"waits up to {max(1, client_t - 15):g}s"
        if push != "off":
            notes += f"; notifications: {push}"
        out.insert(0, (True, f"{label}: configured ({notes})"))
    elif push != "off":
        out.append((True, f"{label}: notifications: {push}"))
    return out


def _check_antigravity() -> list[tuple[bool | None, str]]:
    """The installed agentbus plugin, through `agy plugin list`. Optional: silent unless setup
    was run or the plugin is installed."""
    label = install.LABELS["antigravity"]
    was_set_up = install.state_path("antigravity").exists()
    if shutil.which("agy") is None:
        return [(None, f"{label}: `agy` is not on PATH")] if was_set_up else []
    report = install.Report()
    asked, info = install.agy_plugin(report)
    if not asked:
        return [(None, msg) for _, msg in report.lines]
    if info is None:
        return [(None, f"{label}: the agentbus plugin isn't installed")] if was_set_up else []
    out: list[tuple[bool | None, str]] = []
    if info.get("enabled") is False:
        out.append((False, f"{label}: the agentbus plugin is disabled "
                    f"(`agy plugin enable {install.PLUGIN_NAME}`)"))  # fmt: skip
    try:
        servers = json.loads(Path(info["path"], "mcp_config.json").read_text())["mcpServers"]
        servers = {
            n: s for n, s in servers.items() if str(s.get("command", "")).endswith("bus-shim")
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        servers = {}
    if not servers:
        out.append((False, f"{label}: the agentbus plugin has no bus-shim MCP server"))
    for n, s in servers.items():
        raw = s.get("timeoutSeconds", 0)
        try:
            tool_t = _agy_tool_timeout(raw)
        except (TypeError, ValueError):
            out.append((False, f"{label} [{n}]: timeoutSeconds={raw!r} is not a number"))
            continue
        out += _check_client(f"{label} [{n}]", s.get("env", {}), tool_t)
    return out


def _agy_tool_timeout(raw: Any) -> float | None:
    """Antigravity's per-call timeout for a `timeoutSeconds` value: positive is the limit, 0
    (or unset) keeps the default, negative turns the limit off (None)."""
    if isinstance(raw, bool):
        raise ValueError(raw)
    number = float(raw)  # ValueError/TypeError for anything else
    if not math.isfinite(number):
        raise ValueError(raw)
    if number == 0:
        return float(install.AGY_DEFAULT_TOOL_TIMEOUT_S)
    return number if number > 0 else None


# The client versions the design's assumptions about client behavior were last verified
# against (stdio lifecycle, cancellation, timeouts, notifications, handshakes). See
# docs/client-behavior.md and tests/shim/fixtures/; re-verify with its checklist when a client
# moves on.
VERIFIED_CLIENTS = {
    "claude": ("Claude Code", "2.1.285", "2026-10-05"),
    "codex": ("Codex", "0.160.0", "2026-10-05"),
    "agy": ("Antigravity CLI", "1.5.27", "2026-12-09"),
}


DESKTOP_PLIST = Path("/Applications/Claude.app/Contents/Info.plist")


def _client_version(command: str) -> str | None:
    if shutil.which(command) is None:
        return None
    try:
        out = subprocess.run(
            [command, "--version"], capture_output=True, text=True, timeout=10
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"\d+\.\d+\.\d+", out)
    return m.group(0) if m else None


def _client_versions() -> list[tuple[bool | None, str]]:
    out: list[tuple[bool | None, str]] = []
    for command, (label, verified, when) in VERIFIED_CLIENTS.items():
        found = _client_version(command)
        if found is None:
            continue
        if found == verified:
            out.append((True, f"{label} {found} (client behavior verified {when})"))
        else:
            out.append(
                (
                    None,
                    f"{label} {found}: client behavior was verified against {verified} "
                    f"({when}); re-run the client checklist in "
                    "docs/client-behavior.md",
                )
            )
    try:
        with DESKTOP_PLIST.open("rb") as f:
            desktop = plistlib.load(f).get("CFBundleShortVersionString")
    except (OSError, ValueError, plistlib.InvalidFileException, AttributeError):
        desktop = None
    if isinstance(desktop, str):
        out.append((None, f"Claude Desktop {desktop}: client behavior unverified "
                    "(see docs/client-behavior.md)"))  # fmt: skip
    return out


@app.command()
def doctor(
    live: Annotated[
        bool,
        typer.Option(
            "--live",
            help="Also run each installed shim end to end against the hub (needs ADMIN_TOKEN).",
        ),
    ] = False,
) -> None:
    """Check the hub, the admin token, and the Claude Code / Codex / Claude Desktop /
    Antigravity CLI bus configuration."""
    results: list[tuple[bool | None, str]] = []
    hub_cap_s = 540.0
    try:
        with make_http(state.url) as http:
            health = http.get("/v1/health").json()
        results.append((True, f"hub reachable at {state.url} (version {health['version']})"))
        hub_cap_s = float(health.get("read_hard_cap_s", hub_cap_s))
        if state.token:
            with make_http(state.url) as http:
                r = http.get("/v1/admin/groups", headers={"Authorization": f"Bearer {state.token}"})
            results.append((r.status_code == 200, "admin token accepted" if r.status_code == 200
                            else f"admin token rejected ({r.status_code})"))  # fmt: skip
        else:
            results.append((None, "ADMIN_TOKEN not set; admin commands won't work"))
    except (httpx.TransportError, ValueError, KeyError) as e:
        results.append((False, f"hub not reachable at {state.url} ({type(e).__name__})"))

    claude_servers: dict[str, Any] = {}
    cpath = claude_config_path()
    if cpath.exists():
        try:
            cfg = json.loads(cpath.read_text())
            claude_servers = dict(cfg.get("mcpServers", {}))
            for proj in cfg.get("projects", {}).values():
                claude_servers.update(proj.get("mcpServers", {}))
        except (ValueError, AttributeError):
            results.append((None, f"could not parse {cpath}"))
    claude_bus = {
        n: s for n, s in claude_servers.items() if str(s.get("command", "")).endswith("bus-shim")
    }
    if not claude_bus:
        results.append((None, "Claude Code: no bus-shim MCP server configured"))
    for n, s in claude_bus.items():
        # Claude's tool timeout comes from MCP_TOOL_TIMEOUT at launch; can't see it from here.
        results += _check_client(f"Claude Code [{n}]", s.get("env", {}), None)

    xpath = codex_config_path()
    codex_bus: dict[str, Any] = {}
    if xpath.exists():
        try:
            servers = tomllib.loads(xpath.read_text()).get("mcp_servers", {})
            codex_bus = {
                n: s for n, s in servers.items() if str(s.get("command", "")).endswith("bus-shim")
            }
        except tomllib.TOMLDecodeError:
            results.append((None, f"could not parse {xpath}"))
    if not codex_bus:
        results.append((None, "Codex: no bus-shim MCP server configured"))
    for n, s in codex_bus.items():
        raw_tool_t = s.get("tool_timeout_sec", 60)
        tool_t = _positive(raw_tool_t)
        if tool_t is None:
            results.append(
                (False, f"Codex [{n}]: tool_timeout_sec={raw_tool_t!r} is not a positive number")
            )
            continue
        results += _check_client(f"Codex [{n}]", s.get("env", {}), tool_t)

    dpath = desktop_config_path()
    desktop_bus: dict[str, Any] = {}
    if dpath.exists():
        try:
            servers = json.loads(dpath.read_text()).get("mcpServers", {})
            desktop_bus = {
                n: s for n, s in servers.items() if str(s.get("command", "")).endswith("bus-shim")
            }
        except (ValueError, AttributeError):
            results.append((None, f"could not parse {dpath}"))
    if not desktop_bus and install.state_path("desktop").exists():
        # Desktop is optional: only missed when it was set up.
        results.append((None, "Claude Desktop: no bus-shim MCP server configured"))
    for n, s in desktop_bus.items():
        results += _check_client(f"Claude Desktop [{n}]", s.get("env", {}), None, desktop=True)

    results += _check_antigravity()
    results += _client_versions()

    if live:
        if not state.token:
            results.append((False, "live: ADMIN_TOKEN is needed for --live"))
        elif not any(ok for ok, msg in results if msg.startswith("hub reachable")):
            results.append((False, "live: skipped, the hub isn't reachable"))
        elif any(msg.startswith("admin token rejected") for _, msg in results):
            results.append((False, "live: skipped, the admin token was rejected"))
        else:

            def admin(method: str, path: str, **kw: Any) -> httpx.Response:
                headers = {"Authorization": f"Bearer {state.token}"}
                with make_http(state.url) as http:
                    r = http.request(method, path, headers=headers, **kw)
                r.raise_for_status()
                return r

            for client in install.CLIENTS:
                results += live_check.run(client, state.url, admin, hub_cap_s)

    for ok, msg in results:
        typer.echo(f"[{_mark(ok)}] {msg}")
    # Version lines also start with the label, but setup can't fix those (nor the Desktop
    # timeout note, which is expected).
    clients = [c for c, label in install.LABELS.items() if any(
        (ok is False or (ok is None and "unverified" not in msg))
        and msg.startswith((f"{label}:", f"{label} [", f"{label} live"))
        for ok, msg in results)]  # fmt: skip
    if clients:
        typer.echo(
            "\nTo repair a client's bus config, re-run "
            + " / ".join(f"`agentbus setup {c}`" for c in clients)
            + ": it fixes only what's wrong and keeps the existing secret (`--dry-run` previews)."
        )
    if any(ok is False for ok, _ in results):
        raise typer.Exit(1)


def main() -> None:
    app()
