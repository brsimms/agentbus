"""`agentbus doctor --live`: run the installed shim the way its client would.

For each client with a saved installation (`~/.agentbus/clients/<client>.json`, written by
`agentbus setup`), it launches that exact command with that environment over stdio, does the
handshake the client does, joins a scratch identity, has the hub deliver it a message, reads it
with the configured wait, checks the delivery was acked, stops the shim and checks the session
ended, then retires the scratch identity. That proves the whole path except the model.
Nothing printed contains the secret.
"""

import contextlib
import json
import os
import queue
import secrets
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx

from agentbus.cli import install
from agentbus.url import seg

CLIENT_TIMEOUT_MARGIN_S = 15  # the shim keeps waits this far under the client timeout
GROUP = "doctor"

Check = tuple[bool | None, str]


class _Shim:
    def __init__(self, command: list[str], env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True,
        )  # fmt: skip
        self.lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        self.next_id = 1

    def _pump(self) -> None:
        for line in self.proc.stdout:  # type: ignore[union-attr]
            self.lines.put(line)

    def send(self, msg: dict) -> None:
        self.proc.stdin.write(json.dumps(msg) + "\n")  # type: ignore[union-attr]
        self.proc.stdin.flush()  # type: ignore[union-attr]

    def request(self, method: str, params: dict, timeout: float = 15) -> dict:
        rid = self.next_id
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            msg = json.loads(self.lines.get(timeout=max(0.01, deadline - time.monotonic())))
            if msg.get("id") == rid and "method" not in msg:
                return msg

    def call(self, tool: str, timeout: float = 15, **args: Any) -> dict:
        return self.request("tools/call", {"name": tool, "arguments": args}, timeout)["result"]


def _plan(client: str) -> tuple[list[str], dict[str, str]] | None:
    state = install.load_state(client)
    if not state:
        return None
    settings = state.get("settings") or {}
    config = state.get("config")
    if client == "codex":
        import tomllib

        table = tomllib.loads(config).get("mcp_servers", {}).get("bus", {}) if config else {}
    else:
        table = config or {}
    command = [str(table.get("command", ""))] + [str(a) for a in table.get("args", [])]
    env = {k: str(v) for k, v in (table.get("env") or {}).items()}
    if client == "claude" and settings.get("push"):
        env["BUS_PUSH"] = "claude"  # the claude-bus launcher sets this for the shim
    return command, env


def run(
    client: str,
    hub_url: str,
    admin: Callable[..., Any],
    hub_cap_s: float,
) -> list[Check]:
    """One client's live check. `admin(method, path, **kw)` calls the hub's admin API."""
    label = install.LABELS[client]
    out: list[Check] = []
    if client in ("desktop", "antigravity") and not install.state_path(client).exists():
        return out  # optional: nothing to check unless it was set up
    try:
        plan = _plan(client)
    except Exception as e:  # a malformed saved plan is a result, not a crash
        return [(False, f"{label} live: the saved installation can't be read ({type(e).__name__}); "
                 f"re-run `agentbus setup {client}`")]  # fmt: skip
    if plan is None:
        return [(None, f"{label} live: no saved installation (run `agentbus setup {client}`)")]
    command, env = plan
    if env.get("BUS_URL", install.DEFAULT_URL).rstrip("/") != hub_url:
        return [(False, f"{label} live: its BUS_URL is {env.get('BUS_URL')!r}, hub is {hub_url}")]
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("BUS_")} | env
    # Unique per run: a PID can repeat across machines or runs, and a scratch name
    # that collides with someone else's identity must never be retired by this run.
    name = f"doctor-{secrets.token_hex(4)}"
    joined_ok = False
    try:
        shim = _Shim(command, child_env)
    except Exception as e:  # OSError, or ValueError for e.g. a NUL in a malformed plan
        return [(False, f"{label} live: can't start the shim {command[0]!r} "
                 f"({type(e).__name__}); re-run `agentbus setup {client}`")]  # fmt: skip
    try:
        # 1. the handshake the client does
        if env.get("BUS_PUSH") == "claude":
            r = shim.request("server/discover", {})
            ok = r.get("error", {}).get("code") == -32601
            refused = "refused for channels" if ok else "NOT refused (push won't work)"
            out.append((ok, f"{label} live: server/discover {refused}"))
        r = shim.request("initialize", {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "agentbus-doctor", "version": "0"},
        })  # fmt: skip
        shim.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        out.append(("result" in r, f"{label} live: handshake"))
        # 2. join a scratch identity
        joined = shim.call("join", name=name, group=GROUP)
        summary = joined["content"][0]["text"]
        push = env.get("BUS_PUSH", "off")
        expect = f"notifications: on ({push})" if push != "off" else None
        ok = not joined.get("isError") and (
            (expect in summary) if expect else "notifications" not in summary
        )
        out.append((ok, f"{label} live: join as {GROUP}/{name} (notifications: {push})"))
        if joined.get("isError"):
            return out
        joined_ok = True
        # 3. the hub delivers a message; read it with the configured wait
        posted = admin("POST", "/v1/admin/messages", json={
            "as": {"group": GROUP, "name": "doctor"}, "to": name, "body": "doctor --live ping",
        }).json()  # fmt: skip
        client_t = float(env.get("BUS_CLIENT_TIMEOUT_S", 60))
        got = shim.call("read", timeout=30, wait=True, timeout_s=int(client_t))
        data = got.get("structuredContent", {})
        bodies = [m["body"] for m in data.get("messages", [])]
        out.append((bodies == ["doctor --live ping"], f"{label} live: message delivered"))
        expected_wait = max(1, min(client_t, hub_cap_s, client_t - CLIENT_TIMEOUT_MARGIN_S))
        wait_s = data.get("wait_s")
        if wait_s == round(expected_wait) and "client tool timeout" not in data.get(
            "clamped_by", ""
        ):
            out.append((True, f"{label} live: waits up to {wait_s}s"))
        elif client == "desktop" and "client tool timeout" in data.get("clamped_by", ""):
            # Expected: Desktop keeps the shim's 60 s until its own timeout is verified.
            out.append((True, f"{label} live: waits up to {wait_s}s (Claude Desktop's tool "
                        "timeout is unverified)"))  # fmt: skip
        elif "client tool timeout" in data.get("clamped_by", ""):
            out.append(
                (
                    None,
                    f"{label} live: waits capped at {wait_s}s by the client tool timeout "
                    f"(BUS_CLIENT_TIMEOUT_S={client_t:g}); set 600 with a matching client timeout",
                )
            )
        else:
            out.append((False, f"{label} live: wait was {wait_s}s, expected {expected_wait:g}s"))
        # 4. the delivery was acked (the shim acks after flushing the frame)
        deadline = time.monotonic() + 5
        state = None
        while time.monotonic() < deadline:
            ds = admin("GET", f"/v1/admin/threads/{seg(posted['thread'])}/deliveries").json()
            state = ds[-1]["state"] if ds else None
            if state == "acked":
                break
            time.sleep(0.1)
        out.append((state == "acked", f"{label} live: delivery acked" if state == "acked"
                    else f"{label} live: delivery not acked (state {state})"))  # fmt: skip
        # 5. stopping the shim the way its client does ends its session promptly
        if client == "antigravity":  # closes stdin and sends no signal
            how = "stdin close"
            shim.proc.stdin.close()  # type: ignore[union-attr]
        else:
            how = "SIGTERM"
            shim.proc.send_signal(signal.SIGTERM)
        shim.proc.wait(timeout=5)
        ended = False
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not ended:
            agents = admin("GET", "/v1/admin/agents", params={"group": GROUP}).json()
            ended = not next((a["active"] for a in agents if a["name"] == name), True)
            time.sleep(0.1)
        out.append((ended, f"{label} live: session ended on {how}"))
    except httpx.HTTPStatusError as e:
        out.append((False, f"{label} live: the hub's admin API answered "
                    f"{e.response.status_code}"))  # fmt: skip
    except httpx.HTTPError as e:
        out.append((False, f"{label} live: lost the hub ({type(e).__name__})"))
    except (queue.Empty, subprocess.TimeoutExpired):
        out.append((False, f"{label} live: the shim stopped answering"))
    except Exception as e:  # anything else is a result too; no details that might hold secrets
        out.append((False, f"{label} live: failed ({type(e).__name__})"))
    finally:
        if shim.proc.poll() is None:
            shim.proc.kill()
            with contextlib.suppress(Exception):
                shim.proc.wait(timeout=5)
        # 6. leave nothing behind but the (harmless) doctor group, and only what this run made
        if joined_ok:
            with contextlib.suppress(Exception):  # best-effort; never mask the result
                admin("POST", f"/v1/admin/identities/{seg(GROUP)}/{seg(name)}/retire")
    return out
