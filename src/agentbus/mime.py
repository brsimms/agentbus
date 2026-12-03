"""MIME helpers shared by the hub (export) and the shim (get_blob)."""

TEXT_APPLICATION_TYPES = frozenset(
    {
        "application/json",
        "application/xml",
        "application/yaml",
        "application/x-yaml",
        "application/javascript",
        "application/x-sh",
        "application/toml",
    }
)


def base_type(mime: str) -> str:
    return mime.split(";", 1)[0].strip().lower()


def is_text(mime: str) -> bool:
    t = base_type(mime)
    return (
        t.startswith("text/")
        or t in TEXT_APPLICATION_TYPES
        or t.endswith("+json")
        or t.endswith("+xml")
    )
