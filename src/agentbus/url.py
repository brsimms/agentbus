"""URL helpers shared by the shim and CLI."""

from urllib.parse import quote


def seg(value: str) -> str:
    """Percent-encode one URL path segment so untrusted values cannot traverse routes."""
    return quote(value, safe="")
