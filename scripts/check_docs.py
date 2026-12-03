"""Check the Markdown docs: local links, anchors, and repository paths they mention.

    uv run python scripts/check_docs.py

External links are not fetched.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).parents[1]
SKIP = {".venv", ".git", "node_modules"}
LINK = re.compile(r"\]\(([^)\s]+)\)|<(?:img|source) [^>]*src(?:set)?=\"([^\"]+)\"")
PATH = re.compile(r"`((?:docs|src|tests|tools|examples|skills|scripts)/[\w./-]+\.\w+)`")


def strip_code(text: str) -> str:
    return re.sub(r"```.*?```", "", text, flags=re.S)


def anchors(text: str) -> set[str]:
    """GitHub's heading anchors."""
    out: set[str] = set()
    for heading in re.findall(r"^#{1,6} (.+)$", strip_code(text), re.M):
        plain = re.sub(r"[`*]", "", heading).strip().lower()
        out.add(re.sub(r"[^\w\- ]", "", plain).replace(" ", "-"))
    return out


def problems() -> list[str]:
    files = [f for f in ROOT.rglob("*.md") if not SKIP & set(f.relative_to(ROOT).parts)]
    found = []
    for f in files:
        name = f.relative_to(ROOT)
        text = f.read_text()
        for a, b in LINK.findall(strip_code(text)):
            link = a or b
            if re.match(r"[a-z]+:", link):
                continue
            path, _, anchor = link.partition("#")
            target = (f.parent / path).resolve() if path else f
            if not target.exists():
                found.append(f"{name}: broken link {link}")
            elif anchor and target.suffix == ".md" and anchor not in anchors(target.read_text()):
                found.append(f"{name}: no such heading {link}")
        for path in PATH.findall(text):
            if not (ROOT / path).exists():
                found.append(f"{name}: no such file {path}")
    return found


if __name__ == "__main__":
    bad = problems()
    print("\n".join(bad) or "docs ok")
    sys.exit(bool(bad))
