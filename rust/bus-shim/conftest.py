"""Select the Python or release Rust shim without touching either installed client."""

from pathlib import Path

import pytest

from tests.shim import test_shim_process as process

BINARY = Path(__file__).parent / "target" / "release" / "bus-shim-rust"


@pytest.fixture
def rust_shim(monkeypatch):
    assert BINARY.is_file(), "cargo build --release --manifest-path rust/bus-shim/Cargo.toml"
    monkeypatch.setattr(process, "SHIM", BINARY)
    return BINARY


@pytest.fixture(params=["python", "rust"])
def shim_binary(request, monkeypatch):
    if request.param == "rust":
        assert BINARY.is_file(), "cargo build --release --manifest-path rust/bus-shim/Cargo.toml"
        monkeypatch.setattr(process, "SHIM", BINARY)
    return request.param
