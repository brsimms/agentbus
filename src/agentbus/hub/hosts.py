"""The Host header check (DNS rebinding).

A browser page whose domain is re-pointed at the hub's address becomes same-origin with the hub,
and `join` needs no shared credential. So a page could join a group, read it and message its
agents. Its requests still carry the page's own domain in `Host`, so the hub answers only to
names that can't be someone else's domain: loopback names, IP addresses, and the names containers
use for their host. `BUS_ALLOWED_HOSTS` adds more.
"""

import ipaddress
import re

from agentbus.hub.errors import error_response

# `.internal` is reserved and never resolves publicly.
DEFAULT_HOSTS = frozenset({"localhost", "host.containers.internal", "host.docker.internal"})

# A hostname or IPv4 address, or an IPv6 address in brackets; then an optional port.
_HOST = re.compile(r"(?:\[(?P<v6>[0-9A-Fa-f:.]+)\]|(?P<name>[A-Za-z0-9_.-]+))(?::\d{1,5})?")


def parse_host(value: str) -> str | None:
    """The lowercase host without its port, or None if it's malformed."""
    m = _HOST.fullmatch(value)
    if m is None:
        return None
    return (m["v6"] or m["name"]).lower().removesuffix(".")


def is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class HostCheck:
    """ASGI middleware: refuse requests for hosts the hub doesn't answer to."""

    def __init__(self, app, allowed: frozenset[str]) -> None:
        self.app = app
        self.any = "*" in allowed
        self.allowed = DEFAULT_HOSTS | allowed

    def allows(self, values: list[str]) -> bool:
        if self.any:
            return True
        if len(values) != 1:  # exactly one, or it's ambiguous which one counts
            return False
        host = parse_host(values[0])
        if host is None:
            return False
        return host in self.allowed or host.endswith(".localhost") or is_ip(host)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            values = [v.decode("latin-1") for k, v in scope["headers"] if k == b"host"]
            if not self.allows(values):
                detail = "set BUS_ALLOWED_HOSTS on the hub to allow this host name"
                await error_response(403, "host_not_allowed", detail)(scope, receive, send)
                return
        await self.app(scope, receive, send)
