"""Shim tools: put_blob, get_blob, search."""

import hashlib
from pathlib import Path

import pytest

from agentbus.hub.state import Hub
from tests.shim.harness import ToolFailed, shims

DEV = {"secret": "laptop"}
REV = {"secret": "container"}
TEXT = "héllo ✓ " * 3000  # multibyte, > one 8000-char page


@pytest.fixture(autouse=True)
def in_tmp(tmp_path: Path, monkeypatch) -> None:
    """The shim's default file root is its working directory, as for a client session started
    in a project."""
    monkeypatch.chdir(tmp_path)


async def joined(dev, rev) -> None:
    await dev.call("join", name="developer")
    await rev.call("join", name="reviewer1")


async def test_put_blob_content_and_refs(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await joined(dev, rev)
        b = await dev.call("put_blob", content="-old\n+new\n", name="fix.diff")
        assert set(b) == {"blob_id", "size"} and b["size"] == 10
        await dev.call("send", body="see diff", to="reviewer1", refs=[b["blob_id"]])
        msg = (await rev.call("read"))["messages"][0]
        assert msg["refs"] == [b["blob_id"]]
        got = await rev.call("get_blob", blob_id=b["blob_id"])
        assert got["content"] == "-old\n+new\n" and got["truncated"] is False
        assert got["mime"] == "text/plain; charset=utf-8"


async def test_put_blob_from_path_guesses_mime(app, hub: Hub, tmp_path: Path):
    f = tmp_path / "report.json"
    f.write_text('{"ok": true}')
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        b = await dev.call("put_blob", path=str(f))
    row = hub.db.conn().execute("SELECT mime, name FROM blobs").fetchone()
    assert (row["mime"], row["name"]) == ("application/json", "report.json")
    assert b["size"] == f.stat().st_size


@pytest.mark.parametrize("args", [{}, {"content": "x", "path": "/tmp/x"}])
async def test_put_blob_needs_exactly_one_source(app, hub: Hub, args):
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        with pytest.raises(ToolFailed, match="bad_arguments"):
            await dev.call("put_blob", **args)


async def test_put_blob_unreadable_path(app, hub: Hub, tmp_path: Path):
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        with pytest.raises(ToolFailed, match="cannot_read"):
            await dev.call("put_blob", path=str(tmp_path / "nope.txt"))


async def test_get_blob_pages_multibyte_text(app, hub: Hub):
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        bid = (await dev.call("put_blob", content=TEXT))["blob_id"]
        out, offset, pages = "", 0, 0
        while True:
            page = await dev.call("get_blob", blob_id=bid, offset=offset, max_chars=5000)
            out += page["content"]
            pages += 1
            if not page["truncated"]:
                break
            assert page["returned"] == 5000
            offset = page["next_offset"]
        assert out == TEXT and pages == 5
        assert page["next_offset"] == page["size"] == len(TEXT.encode())


async def test_get_blob_offset_mid_character(app, hub: Hub):
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        bid = (await dev.call("put_blob", content="✓abc"))["blob_id"]
        page = await dev.call("get_blob", blob_id=bid, offset=1)
        assert page["content"] == "abc" and page["next_offset"] == 6


async def test_get_blob_binary_and_save_to(app, hub: Hub, tmp_path: Path):
    data = bytes(range(256)) * 10
    src = tmp_path / "blob.bin"
    src.write_bytes(data)
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        bid = (await dev.call("put_blob", path=str(src)))["blob_id"]
        hint = await dev.call("get_blob", blob_id=bid)
        assert hint == {"mime": "application/octet-stream", "size": 2560, "saved_to": None}
        dest = tmp_path / "out.bin"
        saved = await dev.call("get_blob", blob_id=bid, save_to=str(dest))
        assert saved["saved_to"] == str(dest)
        assert hashlib.sha256(dest.read_bytes()).digest() == hashlib.sha256(data).digest()
        with pytest.raises(ToolFailed, match="file_exists"):
            await dev.call("get_blob", blob_id=bid, save_to=str(dest))
        with pytest.raises(ToolFailed, match="no_such_directory"):
            await dev.call("get_blob", blob_id=bid, save_to=str(tmp_path / "x" / "y.bin"))


async def test_get_blob_unknown(app, hub: Hub):
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        with pytest.raises(ToolFailed, match="blob_not_found"):
            await dev.call("get_blob", blob_id="b_nope")


async def test_search_tool(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await joined(dev, rev)
        t = (await dev.call("send", body="the parser drops commas", to="reviewer1"))["thread"]
        await rev.call("send", body="parser fixed", thread=t)
        res = await rev.call("search", q="parser")
        assert [r["message"]["body"] for r in res["results"]] == [
            "the parser drops commas",
            "parser fixed",
        ]
        assert "seq" not in res["results"][0]["message"]
        assert (await rev.call("search", q="parser", agent="reviewer1"))["results"][0][
            "snippet"
        ] == "[parser] fixed"
        result = await rev.result(rev.start_call("search", q="parser", last_n=1))
        assert result["content"][0]["text"] == "1 matches for 'parser' (older matches exist)"


async def test_blob_tools_listed(app, hub: Hub):
    async with shims(hub, app, DEV) as (dev,):
        rid = dev.next_id
        dev.next_id += 1
        dev.stdin.send({"jsonrpc": "2.0", "id": rid, "method": "tools/list"})
        names = {t["name"] for t in (await dev.response(rid))["result"]["tools"]}
    assert {"put_blob", "get_blob", "search"} <= names


async def test_save_to_rejects_corrupted_blob(app, hub: Hub, tmp_path: Path):
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        bid = (await dev.call("put_blob", content="original"))["blob_id"]
        gid = hub.repo.get_group("default").id
        (hub.config.blob_dir / gid / bid).write_bytes(b"tampered")  # same size, wrong bytes
        dest = tmp_path / "out.txt"
        with pytest.raises(ToolFailed, match="blob_corrupt"):
            await dev.call("get_blob", blob_id=bid, save_to=str(dest))
        assert not dest.exists()


@pytest.mark.parametrize("make", ["file", "dangling_symlink"])
async def test_save_to_never_overwrites_file_created_during_download(
    app, hub: Hub, tmp_path: Path, make
):
    """The destination is absent at the check but appears while the blob is
    downloading. The shim must refuse rather than overwrite (or follow a symlink)."""
    dest = tmp_path / "out.txt"
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        bid = (await dev.call("put_blob", content="from the bus"))["blob_id"]
        real_get = dev.shim.hub.get_blob

        async def racing_get(*args, **kwargs):
            data = await real_get(*args, **kwargs)
            if make == "file":
                dest.write_text("someone else's file")
            else:
                dest.symlink_to(tmp_path / "nowhere")
            return data

        dev.shim.hub.get_blob = racing_get
        with pytest.raises(ToolFailed, match="file_exists"):
            await dev.call("get_blob", blob_id=bid, save_to=str(dest))
    if make == "file":
        assert dest.read_text() == "someone else's file"
    else:
        assert dest.is_symlink() and not (tmp_path / "nowhere").exists()


async def test_save_to_refuses_existing_dangling_symlink(app, hub: Hub, tmp_path: Path):
    dest = tmp_path / "link.txt"
    dest.symlink_to(tmp_path / "missing-target")
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        bid = (await dev.call("put_blob", content="x"))["blob_id"]
        with pytest.raises(ToolFailed, match="file_exists"):
            await dev.call("get_blob", blob_id=bid, save_to=str(dest))
    assert not (tmp_path / "missing-target").exists()


# file roots


async def test_file_tools_stay_inside_the_roots(app, hub: Hub, tmp_path: Path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    secret = outside / "id_ed25519"
    secret.write_text("PRIVATE KEY")
    (tmp_path / "escape").symlink_to(outside)  # a symlink inside the root pointing out
    (tmp_path / "notes.txt").write_text("fine")
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        for bad in (str(secret), "escape/id_ed25519", "../" + outside.name + "/id_ed25519"):
            with pytest.raises(ToolFailed, match="path_outside_roots"):
                await dev.call("put_blob", path=bad)
        assert hub.db.conn().execute("SELECT count(*) FROM blobs").fetchone()[0] == 0
        b = await dev.call("put_blob", path="notes.txt")  # relative to the root: fine
        for bad in (str(outside / "dropped.txt"), "escape/dropped.txt"):
            with pytest.raises(ToolFailed, match="path_outside_roots"):
                await dev.call("get_blob", blob_id=b["blob_id"], save_to=bad)
        assert sorted(p.name for p in outside.iterdir()) == ["id_ed25519"]
        await dev.call("get_blob", blob_id=b["blob_id"], save_to="copy.txt")
        assert (tmp_path / "copy.txt").read_text() == "fine"


async def test_several_roots(app, hub: Hub, tmp_path: Path):
    other = tmp_path.parent / f"{tmp_path.name}-other"
    other.mkdir()
    (other / "log.txt").write_text("log")
    spec = {**DEV, "file_roots": (tmp_path.resolve(), other.resolve())}
    async with shims(hub, app, spec) as (dev,):
        await dev.call("join", name="developer")
        await dev.call("put_blob", path=str(other / "log.txt"))


async def test_relative_paths_use_the_root_when_started_elsewhere(
    app, hub: Hub, tmp_path: Path, monkeypatch
):
    """Antigravity starts the shim in its plugin directory, outside the session's root:
    relative paths must mean the root, never the plugin directory."""
    plugin_dir = tmp_path.parent / f"{tmp_path.name}-plugin"
    plugin_dir.mkdir()
    (plugin_dir / "notes.txt").write_text("plugin file")
    (tmp_path / "notes.txt").write_text("workspace file")
    monkeypatch.chdir(plugin_dir)
    spec = {**DEV, "file_roots": (tmp_path.resolve(),)}
    async with shims(hub, app, spec) as (dev,):
        await dev.call("join", name="developer")
        b = await dev.call("put_blob", path="notes.txt")
        got = await dev.call("get_blob", blob_id=b["blob_id"])
        assert got["content"] == "workspace file"
        saved = await dev.call("get_blob", blob_id=b["blob_id"], save_to="copy.txt")
        assert saved["saved_to"] == str(tmp_path.resolve() / "copy.txt")
    assert sorted(p.name for p in plugin_dir.iterdir()) == ["notes.txt"]


async def test_no_roots_means_no_file_access(app, hub: Hub, tmp_path: Path):
    (tmp_path / "notes.txt").write_text("fine")
    spec = {**DEV, "file_roots": (), "file_roots_problem": "PWD is unset"}
    async with shims(hub, app, spec) as (dev,):
        await dev.call("join", name="developer")
        with pytest.raises(ToolFailed, match=r"file_roots_unavailable: .*PWD is unset"):
            await dev.call("put_blob", path=str(tmp_path / "notes.txt"))
        b = await dev.call("put_blob", content="inline text still works")
        with pytest.raises(ToolFailed, match="file_roots_unavailable"):
            await dev.call("get_blob", blob_id=b["blob_id"], save_to=str(tmp_path / "x.txt"))
        got = await dev.call("get_blob", blob_id=b["blob_id"])
        assert got["content"] == "inline text still works"
    assert not (tmp_path / "x.txt").exists()


def _swap_for_symlink(directory: Path, target: Path) -> None:
    """Replace `directory` with a symlink to `target` (the race a peer could exploit)."""
    directory.rename(directory.with_name(directory.name + "-orig"))
    directory.symlink_to(target, target_is_directory=True)


async def test_upload_refuses_a_directory_swapped_after_validation(
    app, hub: Hub, tmp_path: Path, monkeypatch
):
    """Check-then-open by name could follow a swapped directory."""
    outside = tmp_path.parent / f"{tmp_path.name}-out"
    outside.mkdir()
    (outside / "dummy.txt").write_text("OUTSIDE DUMMY")
    (tmp_path / "files").mkdir()
    (tmp_path / "files" / "dummy.txt").write_text("inside")
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        check = dev.shim.within_roots

        def check_then_swap(path, **kw):
            result = check(path, **kw)
            _swap_for_symlink(tmp_path / "files", outside)
            return result

        monkeypatch.setattr(dev.shim, "within_roots", check_then_swap)
        with pytest.raises(ToolFailed, match="path_outside_roots"):
            await dev.call("put_blob", path="files/dummy.txt")
    assert hub.db.conn().execute("SELECT count(*) FROM blobs").fetchone()[0] == 0


async def test_download_refuses_a_directory_swapped_during_the_download(
    app, hub: Hub, tmp_path: Path, monkeypatch
):
    outside = tmp_path.parent / f"{tmp_path.name}-out2"
    outside.mkdir()
    (tmp_path / "files").mkdir()
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        b = await dev.call("put_blob", content="payload")
        download = dev.shim.hub.get_blob

        async def swap_while_downloading(*a, **kw):
            data = await download(*a, **kw)
            _swap_for_symlink(tmp_path / "files", outside)
            return data

        monkeypatch.setattr(dev.shim.hub, "get_blob", swap_while_downloading)
        with pytest.raises(ToolFailed, match="path_outside_roots"):
            await dev.call("get_blob", blob_id=b["blob_id"], save_to="files/created.txt")
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("swap", ["root", "ancestor"])
def test_swapping_the_root_or_an_ancestor_is_refused(tmp_path: Path, swap):
    """The walk must not trust the root's own path either."""
    from agentbus.shim import fsroots

    base = (tmp_path / "base").resolve()
    root = base / "proj"
    root.mkdir(parents=True)
    (root / "dummy.txt").write_text("inside")
    # an outside tree with the same shape, so a followed symlink would "work"
    out_base = (tmp_path / "evil").resolve()
    (out_base / "proj").mkdir(parents=True)
    (out_base / "proj" / "dummy.txt").write_text("OUTSIDE DUMMY")
    got_root, real = fsroots.locate((root,), root / "dummy.txt", new_file=False)
    _, new = fsroots.locate((root,), root / "created.txt", new_file=True)
    swapped = root if swap == "root" else base
    target = out_base / "proj" if swap == "root" else out_base
    swapped.rename(swapped.with_name(swapped.name + "-orig"))
    swapped.symlink_to(target, target_is_directory=True)
    with pytest.raises(fsroots.OutsideRoots):
        fsroots.read_beneath(got_root, real)
    with pytest.raises(fsroots.OutsideRoots):
        fsroots.create_beneath(got_root, new, b"x")
    assert sorted(p.name for p in (out_base / "proj").iterdir()) == ["dummy.txt"]


async def test_put_blob_rejects_fifo_without_blocking(app, hub: Hub, tmp_path: Path):
    import os

    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        with pytest.raises(ToolFailed, match=r"cannot_read:.*not a regular file"):
            await dev.call("put_blob", path=str(fifo))
    assert hub.db.conn().execute("SELECT count(*) FROM blobs").fetchone()[0] == 0


async def test_put_blob_rejects_oversized_file_before_upload(tmp_path: Path, monkeypatch):
    from agentbus.clock import FakeClock
    from agentbus.hub.app import create_app
    from agentbus.hub.config import HubConfig

    cfg = HubConfig(
        admin_token="test-admin-token",
        db_path=tmp_path / "hub" / "hub.sqlite",
        blob_dir=tmp_path / "hub" / "blobs",
        archive_dir=tmp_path / "hub" / "archive",
        allowed_hosts=frozenset({"hub"}),
        max_blob_bytes=16,
    )
    small_app = create_app(cfg, clock=FakeClock())
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 17)
    ok = tmp_path / "ok.bin"
    ok.write_bytes(b"x" * 16)
    uploaded = []
    async with small_app.router.lifespan_context(small_app):
        small_hub = small_app.state.hub
        async with shims(small_hub, small_app, DEV) as (dev,):
            await dev.call("join", name="developer")
            real_put = dev.shim.hub.put_blob

            async def spy_put(*a, **kw):
                uploaded.append(a)
                return await real_put(*a, **kw)

            monkeypatch.setattr(dev.shim.hub, "put_blob", spy_put)
            with pytest.raises(ToolFailed, match="blob_too_large"):
                await dev.call("put_blob", path=str(big))
            assert uploaded == []  # rejected locally before reading/uploading
            res = await dev.call("put_blob", path=str(ok))
            assert res["size"] == 16 and len(uploaded) == 1
