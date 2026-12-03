"""Public ids: prefixed ULID strings."""

from typing import Literal

from ulid import ULID

Prefix = Literal["g", "i", "s", "t", "m", "b", "e", "d"]
PREFIXES: frozenset[str] = frozenset("gistmbed")


def new_id(prefix: Prefix) -> str:
    if prefix not in PREFIXES:
        raise ValueError(f"unknown id prefix {prefix!r}")
    return f"{prefix}_{ULID()}"


def id_prefix(public_id: str) -> str | None:
    head, sep, _ = public_id.partition("_")
    return head if sep and head in PREFIXES else None
