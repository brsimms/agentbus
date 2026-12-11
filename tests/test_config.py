from pathlib import Path

import pytest

from agentbus.hub.config import ConfigError, HubConfig


def test_admin_token_required():
    with pytest.raises(ConfigError, match="ADMIN_TOKEN"):
        HubConfig.from_env({})


def test_defaults():
    c = HubConfig.from_env({"ADMIN_TOKEN": "x"})
    assert c.db_path == Path.home() / ".agentbus" / "hub.sqlite"
    assert c.blob_dir == Path.home() / ".agentbus" / "blobs"
    assert (c.host, c.port) == ("127.0.0.1", 8765)
    assert c.liveness_grace_s == 60
    assert c.session_expiry_s == 604800
    assert c.read_hard_cap_s == 540
    assert c.read_poll_fallback_s == 5
    assert c.delivery_lease_s == 60
    assert c.idempotency_ttl_s == 86400
    assert c.allow_group_autocreate is True
    assert c.max_body_chars == 20000
    assert c.max_blob_bytes == 20971520


def test_overrides():
    c = HubConfig.from_env(
        {
            "ADMIN_TOKEN": "x",
            "BUS_DB_PATH": "~/elsewhere/db.sqlite",
            "BUS_PORT": "9000",
            "READ_POLL_FALLBACK_S": "0.5",
            "ALLOW_GROUP_AUTOCREATE": "false",
        }
    )
    assert c.db_path == Path.home() / "elsewhere" / "db.sqlite"
    assert c.port == 9000
    assert c.read_poll_fallback_s == 0.5
    assert c.allow_group_autocreate is False


@pytest.mark.parametrize(
    "key,value",
    [
        ("BUS_PORT", "abc"),
        ("BUS_PORT", "0"),
        ("BUS_PORT", "65536"),
        ("DELIVERY_LEASE_S", "-1"),
        ("READ_POLL_FALLBACK_S", "nan"),
        ("READ_POLL_FALLBACK_S", "inf"),
        ("READ_POLL_FALLBACK_S", "-inf"),
        ("ALLOW_GROUP_AUTOCREATE", "maybe"),
    ],
)
def test_invalid_values_rejected(key, value):
    with pytest.raises(ConfigError, match=key):
        HubConfig.from_env({"ADMIN_TOKEN": "x", key: value})


def test_port_upper_bound_accepted():
    assert HubConfig.from_env({"ADMIN_TOKEN": "x", "BUS_PORT": "65535"}).port == 65535


def test_admin_token_from_file(tmp_path):
    f = tmp_path / "token"
    f.write_text("from-file\n")
    assert HubConfig.from_env({"ADMIN_TOKEN_FILE": str(f)}).admin_token == "from-file"
    # the variable wins over the file
    env = {"ADMIN_TOKEN": "from-env", "ADMIN_TOKEN_FILE": str(f)}
    assert HubConfig.from_env(env).admin_token == "from-env"
    with pytest.raises(ConfigError, match="cannot read"):
        HubConfig.from_env({"ADMIN_TOKEN_FILE": str(tmp_path / "missing")})
    (tmp_path / "empty").write_text("\n")
    with pytest.raises(ConfigError, match="required"):
        HubConfig.from_env({"ADMIN_TOKEN_FILE": str(tmp_path / "empty")})


def test_shim_push_settings():
    from agentbus.shim.config import ConfigError as ShimConfigError
    from agentbus.shim.config import ShimConfig

    base = {"BUS_SECRET": "s" * 40}
    c = ShimConfig.from_env(base)
    assert (c.push, c.push_interval_s, c.codex_bin) == ("off", 3, "codex")
    assert c.push_quiet_s == 0.025
    assert c.codex_app_server_socket is None and not c.claude_direct
    assert ShimConfig.from_env(base | {"BUS_PUSH_QUIET_S": "5"}).push_quiet_s == 5
    c = ShimConfig.from_env(base | {"BUS_PUSH": "Claude", "BUS_PUSH_INTERVAL_S": "90"})
    assert (c.push, c.push_interval_s) == ("claude", 90)
    assert (
        ShimConfig.from_env(base | {"BUS_PUSH": "codex", "BUS_CODEX_BIN": "/x/codex"}).codex_bin
        == "/x/codex"
    )
    with pytest.raises(ShimConfigError, match="BUS_PUSH"):
        ShimConfig.from_env(base | {"BUS_PUSH": "sms"})
    with pytest.raises(ShimConfigError, match="BUS_PUSH_INTERVAL_S"):
        ShimConfig.from_env(base | {"BUS_PUSH_INTERVAL_S": "0"})

    codex = base | {"BUS_PUSH": "codex", "BUS_CODEX_APP_SERVER_SOCKET": "/tmp/codex.sock"}
    assert ShimConfig.from_env(codex).codex_app_server_socket == Path("/tmp/codex.sock")
    with pytest.raises(ShimConfigError, match="absolute local socket"):
        ShimConfig.from_env(codex | {"BUS_CODEX_APP_SERVER_SOCKET": "ws://example.org"})
    claude = base | {"BUS_PUSH": "claude", "BUS_CLAUDE_DIRECT": "1"}
    assert ShimConfig.from_env(claude).claude_direct
    assert not ShimConfig.from_env(claude | {"BUS_PUSH": "off"}).claude_direct
    with pytest.raises(ShimConfigError, match="must be 0 or 1"):
        ShimConfig.from_env(claude | {"BUS_CLAUDE_DIRECT": "yes"})


def test_shim_file_roots(tmp_path, monkeypatch):
    import os

    from agentbus.shim.config import ConfigError as ShimConfigError
    from agentbus.shim.config import ShimConfig

    base = {"BUS_SECRET": "s" * 40}
    monkeypatch.chdir(tmp_path)
    assert ShimConfig.from_env(base).file_roots == (tmp_path.resolve(),)
    a, b = tmp_path / "a", tmp_path / "b"
    roots = ShimConfig.from_env(base | {"BUS_FILE_ROOTS": f"{a}{os.pathsep}{b}"}).file_roots
    assert roots == (a.resolve(), b.resolve())
    assert ShimConfig.from_env(base | {"BUS_FILE_ROOTS": "/"}).file_roots == (Path("/"),)
    for empty in ("", " ", os.pathsep):
        with pytest.raises(ShimConfigError, match="BUS_FILE_ROOTS is set but empty"):
            ShimConfig.from_env(base | {"BUS_FILE_ROOTS": empty})


def test_shim_file_roots_from_pwd(tmp_path, monkeypatch):
    """Antigravity starts the shim in its plugin directory, so the session's directory comes
    from the PWD it inherits; without a usable one the file tools get no roots at all."""
    from agentbus.shim.config import ConfigError as ShimConfigError
    from agentbus.shim.config import ShimConfig

    plugin_dir, workspace = tmp_path / "plugin", tmp_path / "work"
    plugin_dir.mkdir()
    workspace.mkdir()
    monkeypatch.chdir(plugin_dir)
    base = {"BUS_SECRET": "s" * 40, "BUS_FILE_ROOTS_FROM": "pwd"}
    c = ShimConfig.from_env(base | {"PWD": str(workspace)})
    assert c.file_roots == (workspace.resolve(),) and c.file_roots_problem is None
    for bad in ({}, {"PWD": ""}, {"PWD": "work"}, {"PWD": str(tmp_path / "missing")}):
        c = ShimConfig.from_env(base | bad)
        assert c.file_roots == () and "PWD" in c.file_roots_problem
    # an explicit BUS_FILE_ROOTS wins
    c = ShimConfig.from_env(base | {"PWD": str(workspace), "BUS_FILE_ROOTS": str(plugin_dir)})
    assert c.file_roots == (plugin_dir.resolve(),)
    assert ShimConfig.from_env(base | {"BUS_FILE_ROOTS_FROM": "CWD"}).file_roots == (
        plugin_dir.resolve(),
    )
    with pytest.raises(ShimConfigError, match="BUS_FILE_ROOTS_FROM"):
        ShimConfig.from_env(base | {"BUS_FILE_ROOTS_FROM": "roots"})


def test_shim_secret_file(tmp_path):
    from agentbus.shim.config import ConfigError as ShimConfigError
    from agentbus.shim.config import ShimConfig

    f = tmp_path / "bus.secret"
    f.write_text("f" * 40 + "\n")
    f.chmod(0o600)
    assert ShimConfig.from_env({"BUS_SECRET_FILE": str(f)}).secret == "f" * 40
    # the variable wins over the file, as for the hub's ADMIN_TOKEN_FILE
    env = {"BUS_SECRET": "v" * 40, "BUS_SECRET_FILE": str(f)}
    assert ShimConfig.from_env(env).secret == "v" * 40
    for mode in (0o640, 0o604):
        f.chmod(mode)
        with pytest.raises(ShimConfigError, match="chmod 600"):
            ShimConfig.from_env({"BUS_SECRET_FILE": str(f)})
    f.chmod(0o600)
    with pytest.raises(ShimConfigError, match="absolute"):
        ShimConfig.from_env({"BUS_SECRET_FILE": "bus.secret"})
    with pytest.raises(ShimConfigError, match="cannot read"):
        ShimConfig.from_env({"BUS_SECRET_FILE": str(tmp_path / "missing")})
    short = tmp_path / "short"
    short.write_text("abc\n")
    short.chmod(0o600)
    with pytest.raises(ShimConfigError, match="at least"):
        ShimConfig.from_env({"BUS_SECRET_FILE": str(short)})
    binary = tmp_path / "binary"
    binary.write_bytes(b"\xff" * 40)
    binary.chmod(0o600)
    with pytest.raises(ShimConfigError, match="not UTF-8 text"):
        ShimConfig.from_env({"BUS_SECRET_FILE": str(binary)})


def test_archive_dir_setting(tmp_path):
    assert HubConfig.from_env({"ADMIN_TOKEN": "x"}).archive_dir.name == "archive"
    c = HubConfig.from_env({"ADMIN_TOKEN": "x", "BUS_ARCHIVE_DIR": str(tmp_path / "arch")})
    assert c.archive_dir == tmp_path / "arch"
