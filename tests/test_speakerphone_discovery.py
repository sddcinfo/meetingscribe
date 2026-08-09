"""Tests for `speakerphone.discovery.list_present_device_keys`.

The Hardware admin tab filters its device list by `present_devices` so
the panel doesn't pretend an SP3022 is plugged in when only an SP325 is
connected. These tests pin that walker against a synthetic
`/sys/bus/hid/devices` layout.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from meeting_scribe.speakerphone import discovery


def _make_hid_entry(root: Path, dirname: str, hid_id: str) -> None:
    entry = root / dirname
    entry.mkdir(parents=True)
    (entry / "uevent").write_text(f"DRIVER=hid-generic\nHID_ID={hid_id}\n")


def test_list_present_picks_up_sp325_only(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "hid"
    root.mkdir()
    _make_hid_entry(root, "0003:413C:8223.0001", "0003:0000413C:00008223")
    monkeypatch.setattr(discovery, "_HID_ROOT", root)

    assert discovery.list_present_device_keys() == ["413c:8223"]


def test_list_present_returns_empty_when_nothing_plugged_in(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "hid"
    root.mkdir()
    # A non-Dell device on the HID bus (e.g. a USB keyboard) shouldn't
    # leak into the speakerphone list.
    _make_hid_entry(root, "0003:046D:C52B.0001", "0003:0000046D:0000C52B")
    monkeypatch.setattr(discovery, "_HID_ROOT", root)

    assert discovery.list_present_device_keys() == []


def test_list_present_dedupes_multi_interface_devices(monkeypatch, tmp_path: Path) -> None:
    # Speakerphones typically expose several HID interfaces (telephony,
    # consumer-page, vendor-page); each registers a separate
    # /sys/bus/hid/devices/ entry with the same vid:pid. The helper must
    # collapse them to one catalog key per device.
    root = tmp_path / "hid"
    root.mkdir()
    _make_hid_entry(root, "0003:413C:8223.0001", "0003:0000413C:00008223")
    _make_hid_entry(root, "0003:413C:8223.0002", "0003:0000413C:00008223")
    _make_hid_entry(root, "0003:413C:8223.0003", "0003:0000413C:00008223")
    monkeypatch.setattr(discovery, "_HID_ROOT", root)

    assert discovery.list_present_device_keys() == ["413c:8223"]


def test_list_present_returns_empty_when_sysfs_missing(monkeypatch) -> None:
    monkeypatch.setattr(discovery, "_HID_ROOT", Path("/nonexistent/hid"))
    assert discovery.list_present_device_keys() == []


def test_list_present_tolerates_malformed_hid_id(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "hid"
    root.mkdir()
    entry = root / "weird"
    entry.mkdir()
    (entry / "uevent").write_text("HID_ID=garbage\n")
    # And a real one alongside
    _make_hid_entry(root, "0003:413C:8223.0001", "0003:0000413C:00008223")
    monkeypatch.setattr(discovery, "_HID_ROOT", root)

    assert discovery.list_present_device_keys() == ["413c:8223"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
