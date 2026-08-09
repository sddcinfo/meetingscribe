"""Persisted glasses/ring battery status file: write, merge, read, freshness.

Dependency-free (no inmo driver): battery_status.py is pure stdlib, so these
run without ``pytest.importorskip("inmo_go3")``.
"""

from __future__ import annotations

from sovereignsight_hub import battery_status


def test_status_path_follows_xdg_runtime_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    path = battery_status.status_path()
    assert path == tmp_path / "meeting-scribe-glasses" / "sidecar-battery.json"


def test_read_status_is_none_when_absent(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert battery_status.read_status() is None


def test_read_status_is_none_on_corrupt_json(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    path = battery_status.status_path()
    path.parent.mkdir(parents=True)
    path.write_text("not json", encoding="utf-8")
    assert battery_status.read_status() is None


def test_record_battery_writes_glasses_only(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    battery_status.record_battery(glasses_pct=87, ts=1000.0)

    status = battery_status.read_status()
    assert status == {"glasses": {"pct": 87, "ts": 1000.0}, "ring": None}


def test_record_battery_ring_needs_both_pct_and_mac(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    # pct alone (no mac) must not fabricate a ring entry.
    battery_status.record_battery(ring_pct=50, ts=1000.0)
    assert battery_status.read_status() is None

    battery_status.record_battery(ring_pct=50, ring_mac="0c:86:29:c9:16:f5", ts=1000.0)
    status = battery_status.read_status()
    assert status["ring"] == {"pct": 50, "mac": "0c:86:29:c9:16:f5", "ts": 1000.0}
    assert status["glasses"] is None


def test_record_battery_preserves_the_other_device_untouched(tmp_path, monkeypatch):
    """A glasses-only update must not erase a still-valid ring reading, and
    vice versa: each device's freshness is tracked independently."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    battery_status.record_battery(glasses_pct=90, ts=1000.0)
    battery_status.record_battery(ring_pct=60, ring_mac="0c:86:29:c9:16:f5", ts=1010.0)

    status = battery_status.read_status()
    assert status["glasses"] == {"pct": 90, "ts": 1000.0}
    assert status["ring"] == {"pct": 60, "mac": "0c:86:29:c9:16:f5", "ts": 1010.0}

    # A fresh glasses-only reading updates glasses and leaves ring exactly as it was.
    battery_status.record_battery(glasses_pct=91, ts=1020.0)
    status = battery_status.read_status()
    assert status["glasses"] == {"pct": 91, "ts": 1020.0}
    assert status["ring"] == {"pct": 60, "mac": "0c:86:29:c9:16:f5", "ts": 1010.0}


def test_record_battery_neither_device_is_a_noop(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    battery_status.record_battery()
    assert battery_status.status_path().exists() is False


def test_last_seen_record_survives_after_the_writer_stops(tmp_path, monkeypatch):
    """The file is never unlinked: a later read (e.g. after the sidecar process
    exits) still returns the last-written value."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    battery_status.record_battery(glasses_pct=42, ts=500.0)
    # Nothing tears the file down between "sessions": just read it again.
    status = battery_status.read_status()
    assert status["glasses"]["pct"] == 42


def test_describe_device_absent():
    desc = battery_status.describe_device(None)
    assert desc == {"available": False, "pct": None, "mac": None, "stale": False, "age_s": None}


def test_describe_device_fresh():
    desc = battery_status.describe_device({"pct": 80, "ts": 1000.0}, now=1010.0)
    assert desc["available"] is True
    assert desc["pct"] == 80
    assert desc["stale"] is False
    assert desc["age_s"] == 10.0


def test_describe_device_stale_past_the_freshness_window():
    now = 1000.0 + battery_status.FRESHNESS_WINDOW_S + 1
    desc = battery_status.describe_device({"pct": 55, "ts": 1000.0}, now=now)
    assert desc["available"] is True
    assert desc["stale"] is True
    assert desc["pct"] == 55  # still returned: callers render "last seen"
