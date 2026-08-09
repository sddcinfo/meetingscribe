"""Unit tests for wan_stamps: PSK stamp store + profile-drift classifier (B1).

The stamp sidecar records which WAN PSK a profile carries (by ref name + a
salted hash) so the reconciler can tell a benign SSID/band change from a
security-class change or a PSK rotation, both of which force nmcli delete+add.
All pure / file-backed, so tested directly with XDG_STATE_HOME pointed at tmp.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

# wan_stamps <-> wifi_wan form a bottom-re-export cycle; wifi_wan is the entry
# point that resolves it and re-exports every stamp helper.
from meeting_scribe import wifi_wan as wan_stamps


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def test_stamps_path_honors_xdg(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    assert wan_stamps._stamps_path() == tmp_path / "s" / "meeting-scribe" / "wan-stamps.json"


def test_load_stamps_empty_when_absent() -> None:
    assert wan_stamps._load_stamps() == {}


def test_write_read_delete_roundtrip() -> None:
    wan_stamps._write_stamp("wan0", psk_ref="age:wan0", psk_hash_value="abcd1234")
    assert wan_stamps._read_stamp("wan0") == {"psk_ref": "age:wan0", "psk_hash": "abcd1234"}
    # Persisted on disk as JSON.
    on_disk = json.loads(wan_stamps._stamps_path().read_text())
    assert on_disk["wan0"]["psk_hash"] == "abcd1234"
    wan_stamps._delete_stamp("wan0")
    assert wan_stamps._read_stamp("wan0") == {"psk_ref": "", "psk_hash": ""}


def test_delete_missing_is_noop() -> None:
    wan_stamps._delete_stamp("nope")  # must not raise


def test_write_stamp_overwrites_namespace() -> None:
    wan_stamps._write_stamp("wan0", "ref1", "h1")
    wan_stamps._write_stamp("wan0", "ref2", "h2")
    assert wan_stamps._read_stamp("wan0") == {"psk_ref": "ref2", "psk_hash": "h2"}


def test_load_stamps_tolerates_malformed_json() -> None:
    p = wan_stamps._stamps_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{not valid json")
    assert wan_stamps._load_stamps() == {}


def test_psk_hash_empty_for_none_or_empty() -> None:
    assert wan_stamps._psk_hash(None, "p") == ""
    assert wan_stamps._psk_hash("", "p") == ""


def test_psk_hash_deterministic_and_salted() -> None:
    h1 = wan_stamps._psk_hash("secret", "profileA")
    assert h1 == wan_stamps._psk_hash("secret", "profileA")  # deterministic
    assert len(h1) == 16
    # Same PSK, different profile salt -> different hash.
    assert h1 != wan_stamps._psk_hash("secret", "profileB")


def _live(**over: str) -> dict[str, str]:
    base = {
        "key_mgmt": "wpa-psk",
        "ssid": "Net",
        "bssid": "",
        "band": "auto",
        "psk_ref_stamp": "ref",
        "psk_hash_stamp": "hash",
    }
    base.update(over)
    return base


def _drift(live: dict[str, str], **kw: object) -> str:
    args = {
        "desired_key_mgmt": "wpa-psk",
        "desired_psk_ref": "ref",
        "desired_psk_hash": "hash",
        "desired_ssid": "Net",
        "desired_bssid": None,
        "desired_band": "auto",
    }
    args.update(kw)
    return wan_stamps._profile_drift(live, **args)  # type: ignore[arg-type]


def test_drift_none_when_identical() -> None:
    assert _drift(_live()) == "none"


def test_drift_security_class_on_keymgmt_change() -> None:
    assert _drift(_live(key_mgmt="sae")) == "security_class"


def test_drift_security_class_on_psk_ref_change() -> None:
    assert _drift(_live(psk_ref_stamp="other")) == "security_class"


def test_drift_psk_rotation_on_hash_change() -> None:
    assert _drift(_live(psk_hash_stamp="stale")) == "psk_rotation"


def test_drift_benign_on_ssid_band_bssid() -> None:
    assert _drift(_live(ssid="Renamed")) == "benign"
    assert _drift(_live(band="5"), desired_band="2.4") == "benign"
    assert _drift(_live(bssid="AA:BB:CC:DD:EE:FF")) == "benign"


def test_read_live_profile_unescapes_and_lowercases_bssid(monkeypatch) -> None:
    """``nmcli -t`` backslash-escapes colons in values and reports BSSIDs
    uppercase; the live read must normalize both, or a BSSID-pinned
    profile can never classify as "none" and every wan_up (incl. the
    reconciler's 30s re-up) takes the benign-modify path."""
    import asyncio
    import subprocess

    async def _fake_run(argv, timeout):
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=(
                "802-11-wireless-security.key-mgmt:wpa-psk\n"
                "802-11-wireless.ssid:Cafe\\:Guest\n"
                "802-11-wireless.bssid:AA\\:BB\\:CC\\:DD\\:EE\\:FF\n"
                "802-11-wireless.band:a\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(wan_stamps, "NMCLI_RUNNER", _fake_run)
    live = asyncio.run(wan_stamps._read_live_profile("meeting-scribe-sta-x"))
    assert live is not None
    assert live["bssid"] == "aa:bb:cc:dd:ee:ff"
    assert live["ssid"] == "Cafe:Guest"
    # Round trip: the normalized live shape classifies as no-drift.
    drift = wan_stamps._profile_drift(
        {**live, "psk_ref_stamp": "ref", "psk_hash_stamp": "hash"},
        desired_key_mgmt="wpa-psk",
        desired_psk_ref="ref",
        desired_psk_hash="hash",
        desired_ssid="Cafe:Guest",
        desired_bssid="aa:bb:cc:dd:ee:ff",
        desired_band="a",
    )
    assert drift == "none"
