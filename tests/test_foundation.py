from datetime import UTC, datetime

import pytest

from agentbus.clock import FakeClock, from_iso, to_iso
from agentbus.ids import id_prefix, new_id


def test_iso_format_ms_precision_z_suffix():
    dt = datetime(2026, 10, 1, 12, 34, 56, 789123, tzinfo=UTC)
    assert to_iso(dt) == "2026-10-01T12:34:56.789Z"
    assert from_iso(to_iso(dt)) == dt.replace(microsecond=789000)


def test_fake_clock_advances(clock: FakeClock):
    t0 = clock.now()
    clock.advance(61)
    assert (clock.now() - t0).total_seconds() == 61


@pytest.mark.parametrize("prefix", list("gistmbed"))
def test_new_id_prefixes(prefix):
    i = new_id(prefix)
    assert i.startswith(f"{prefix}_") and len(i) == 28
    assert id_prefix(i) == prefix


def test_new_id_rejects_unknown_prefix():
    with pytest.raises(ValueError):
        new_id("x")  # type: ignore[arg-type]
