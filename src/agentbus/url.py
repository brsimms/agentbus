"""URL helpers shared by the shim and CLI."""

from urllib.parse import quote


def seg(value: str) -> str:
    """Percent-encode one URL path segment so untrusted values cannot traverse routes.

    Rejects empty strings and dot-segments (`.` and `..`), which `quote()` leaves literal
    and HTTP clients normalize against parent paths.
    """
    if value in ("", ".", ".."):
        raise ValueError(f"invalid path segment {value!r}")
    return quote(value, safe="")
