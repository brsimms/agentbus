"""The Host header check: a web page that rebinds its own domain to the hub's address must not be
able to use the hub as its own origin."""

import httpx
import pytest

from agentbus.hub.config import ConfigError, HubConfig
from tests.helpers import assert_error
from tests.hubproc import running_hub

PROOF = "a" * 64


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "localhost:8765",
        "LOCALHOST:8765",
        "app.localhost:8765",
        "127.0.0.1:8765",
        "192.0.2.7:8765",  # an IP address can't be rebound
        "[::1]:8765",
        "[::1]",
        "host.containers.internal:8765",
        "host.docker.internal:8765",
        "localhost.:8765",
    ],
)
async def test_expected_hosts_are_served(client, host):
    r = await client.get("/v1/health", headers={"Host": host})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize(
    "host",
    [
        "attacker.example",
        "attacker.example:8765",
        "localhost.attacker.example",
        "127.0.0.1.attacker.example:8765",
        "notlocalhost",
        "agentbus-hub:8765",  # a container's name: allowed only when configured
        "[::1].attacker.example",
        "[::1",
        "localhost:8765:1",
        "localhost:port",
        "user@localhost",
        "",
    ],
)
async def test_other_hosts_are_refused_everywhere(client, host):
    for method, path in (("GET", "/v1/health"), ("GET", "/ui/"), ("POST", "/v1/join")):
        body = {"group": "default", "name": "evil", "proof": PROOF} if method == "POST" else None
        r = await client.request(method, path, json=body, headers={"Host": host})
        assert_error(r, 403, "host_not_allowed")


async def test_a_refused_join_claims_nothing(client, hub):
    await client.post(
        "/v1/join",
        json={"group": "rebound", "name": "evil", "proof": PROOF},
        headers={"Host": "attacker.example", "Origin": "http://attacker.example"},
    )
    assert hub.repo.get_group("rebound") is None


async def test_configured_hosts_and_wildcard(client_with):
    async with client_with(allowed_hosts=frozenset({"agentbus-hub", "bus.example.com"})) as c:
        for host in ("agentbus-hub:8765", "BUS.example.com"):
            assert (await c.get("/v1/health", headers={"Host": host})).status_code == 200
        r = await c.get("/v1/health", headers={"Host": "other.example.com"})
        assert_error(r, 403, "host_not_allowed")
    async with client_with(allowed_hosts=frozenset({"*"})) as c:
        r = await c.get("/v1/health", headers={"Host": "anything.example"})
        assert r.status_code == 200


async def test_the_bind_host_is_allowed(client_with):
    async with client_with(host="mybox.lan") as c:
        r = await c.get("/v1/health", headers={"Host": "mybox.lan:8765"})
        assert r.status_code == 200


def test_config():
    def hosts(value):
        return HubConfig.from_env({"ADMIN_TOKEN": "x", "BUS_ALLOWED_HOSTS": value}).allowed_hosts

    assert HubConfig.from_env({"ADMIN_TOKEN": "x"}).allowed_hosts == frozenset()
    assert hosts("agentbus-hub, Bus.Example.com ,") == {"agentbus-hub", "bus.example.com"}
    assert hosts("*") == {"*"}
    for bad in ("http://x", "x:8765", "x/y", "*.example.com"):
        with pytest.raises(ConfigError, match="BUS_ALLOWED_HOSTS"):
            hosts(bad)


def test_duplicate_or_missing_host_on_the_wire(tmp_path):
    """Raw requests, which no HTTP client library would send."""
    import socket

    with running_hub(tmp_path) as hub:
        port = int(hub.url.rsplit(":", 1)[1])

        def status(*headers: str) -> int:
            with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
                lines = ["GET /v1/health HTTP/1.1", *headers, "Connection: close", "", ""]
                s.sendall("\r\n".join(lines).encode())
                return int(s.makefile("rb").readline().split()[1])

        assert status("Host: localhost") == 200
        assert status("Host: attacker.example") == 403
        assert status() in (400, 403)
        assert status("Host: localhost", "Host: attacker.example") in (400, 403)
        assert httpx.get(hub.url + "/v1/health").status_code == 200
