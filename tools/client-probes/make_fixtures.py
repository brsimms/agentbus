"""Turn `capture_proxy.py` logs into the redacted handshake fixtures in tests/shim/fixtures/.

    uv run python tools/client-probes/make_fixtures.py CAPTURE_DIR CLAUDE_VERSION CODEX_VERSION \
        [AGY_VERSION]

Each client's capture is CAPTURE_DIR/<fixture name>.jsonl. A client whose version isn't given is
skipped, so its existing fixture is kept.

Keeps only the client's frames, in order, through the first `tools/call` (join). Ids that
identify this machine or session (Claude tool-use ids, Codex call/session/turn/item ids,
Antigravity conversation ids and progress tokens, the model and the turn time) become
stable placeholders with the same shape; paths become <path>. Client names, versions,
capabilities and protocol versions are kept: they're what the tests are about.
"""

import json
import re
import sys
from datetime import date
from pathlib import Path

OUT = Path(__file__).parents[2] / "tests" / "shim" / "fixtures"
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TOOLU = re.compile(r"toolu_[A-Za-z0-9]+")
ITEM = re.compile(r"\bctc_[A-Za-z0-9]+")
MODEL = re.compile(r'("model": )"[^"]*"')
STARTED = re.compile(r'("turn_started_at_unix_ms": )\d+')
PATH = re.compile(r"(/Users|/home|/private|/var|/tmp)/[^\"\s]*")


def redact(text: str) -> str:
    uuids: dict[str, str] = {}

    def stable(m: re.Match) -> str:
        n = uuids.setdefault(m.group(0), str(len(uuids) + 1))
        return f"00000000-0000-7000-8000-{int(n):012d}"

    text = UUID.sub(stable, text)
    text = TOOLU.sub("toolu_FIXTURE", text)
    text = ITEM.sub("ctc_FIXTURE", text)
    text = MODEL.sub(r'\1"gpt-fixture"', text)
    text = STARTED.sub(r"\g<1>1700000000000", text)
    return PATH.sub("<path>", text)


def frames(capture: Path) -> list[dict]:
    out = []
    for line in capture.read_text().splitlines():
        rec = json.loads(line)
        if rec["dir"] != "client":
            continue
        out.append(rec["msg"])
        if rec["msg"].get("method") == "tools/call":
            break
    return out


def main(
    capture_dir: str, claude_version: str, codex_version: str, agy_version: str | None = None
) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    cases = [
        ("claude-plain", "Claude Code", claude_version, "off",
         "no push: Claude Code negotiates protocol 2026-07-28 via server/discover"),
        ("claude-push", "Claude Code", claude_version, "claude",
         "BUS_PUSH=claude: the shim refuses server/discover; Claude Code falls back to initialize"),
        ("codex", "Codex", codex_version, "codex",
         "Codex: classic initialize; the session id arrives in tools/call _meta (threadId)"),
        ("antigravity", "Antigravity CLI", agy_version, "off",
         "Antigravity CLI: protocol 2026-07-28 via server/discover; tools/call _meta carries "
         "antigravity.google/conversation_id and root_conversation_id"),
    ]  # fmt: skip
    for name, client, version, push, note in cases:
        if not version:
            continue
        fixture = {
            "client": client,
            "version": version,
            "captured": date.today().isoformat(),
            "push": push,
            "note": note,
            "frames": frames(Path(capture_dir) / f"{name}.jsonl"),
        }
        (OUT / f"{name}.json").write_text(redact(json.dumps(fixture, indent=2)) + "\n")
        print(f"wrote {OUT / name}.json ({len(fixture['frames'])} frames)")


if __name__ == "__main__":
    main(*sys.argv[1:5])
