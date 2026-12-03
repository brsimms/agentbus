"""Shared validation rules and API models."""

import re

NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def is_valid_name(name: str) -> bool:
    """Group and identity names."""
    return NAME_RE.fullmatch(name) is not None
