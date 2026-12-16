"""Opening files strictly beneath the shim's file roots.

Checking a path and then opening it by name is a race: between the two, a directory on the way
(below the root, the root itself, or one of its ancestors) can be swapped for a symlink that
points elsewhere. So the opens here walk the fully resolved path from `/` one component at a
time with `O_NOFOLLOW`, each relative to the previous directory's descriptor, and open or
create the final file relative to its parent's descriptor. A symlink appearing anywhere on the
way makes the open fail instead of escaping.
"""

import errno
import os
import stat
from pathlib import Path


class OutsideRoots(Exception):
    """The path isn't (or is no longer) inside a file root."""


class FileTooLarge(Exception):
    """The file exceeds the maximum blob size."""


def base_dir(roots: tuple[Path, ...]) -> Path:
    """What a relative path is relative to: the working directory when it lies inside a root
    (the usual case: the client started the shim in its session's directory), else the first
    root. A client that starts the shim elsewhere (Antigravity: its plugin directory) must not
    make relative paths mean that directory."""
    cwd = Path.cwd().resolve()
    if not roots or any(cwd == root or root in cwd.parents for root in roots):
        return cwd
    return roots[0]


def locate(roots: tuple[Path, ...], path: Path, *, new_file: bool) -> tuple[Path, Path]:
    """`(root, real path)` for `path` if it lies inside one of `roots`, else OutsideRoots.

    Symlinks are resolved first, so a link *inside* a root that points elsewhere in the roots is
    fine. A file to create keeps its final name unresolved: the exclusive create refuses a
    symlink there rather than following it.
    """
    if not path.is_absolute():
        path = base_dir(roots) / path
    real = path.parent.resolve() / path.name if new_file else path.resolve()
    for root in roots:
        if real == root or root in real.parents:
            return root, real
    raise OutsideRoots(str(path))


def _parent_fd(root: Path, real: Path) -> tuple[int, str]:
    """A descriptor for `real`'s parent and the final component's name, reached from `/` with
    no symlink followed anywhere: not below the root, not at the root, not above it (swapping
    the root or an ancestor must fail too). Roots and `real` are fully resolved, so
    their paths contain no symlinks; any that appears since makes this fail."""
    if not real.relative_to(root).parts:
        raise IsADirectoryError(errno.EISDIR, "is a directory", str(real))
    parts = real.parts  # ("/", "a", "b", ..., name)
    fd = os.open(parts[0], os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[1:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except OSError as e:
        os.close(fd)
        if e.errno in (errno.ELOOP, errno.ENOTDIR):
            raise OutsideRoots(str(real)) from None  # a directory became a symlink
        raise
    return fd, parts[-1]


def read_beneath(root: Path, real: Path, max_bytes: int | None = None) -> bytes:
    """Read a regular file beneath `root`. Opens non-blocking and checks `S_ISREG` on the fd
    so FIFOs or special devices never block, and caps reads when `max_bytes` is set."""
    parent, name = _parent_fd(root, real)
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise OutsideRoots(str(real)) from None
            raise
    finally:
        os.close(parent)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(real))
        if max_bytes is not None and st.st_size > max_bytes:
            raise FileTooLarge(max_bytes)
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as f:
        if max_bytes is None:
            return f.read()
        data = f.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise FileTooLarge(max_bytes)
        return data


def create_beneath(root: Path, real: Path, data: bytes) -> None:
    """Create a new file (never overwrite, never through a symlink) and write `data`."""
    parent, name = _parent_fd(root, real)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(name, flags, 0o666, dir_fd=parent)  # FileExistsError if anything is there
    finally:
        os.close(parent)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
