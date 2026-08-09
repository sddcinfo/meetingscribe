"""WAN-profile security enum - dual-read + dual-write + rollback shape.

These tests pin the Phase 2 schema contract:

  * **Dual-read** - the validator accepts both legacy
    ``{open: bool, psk_ref}`` and Phase-2 ``{security, psk_ref, channel}``
    profiles.
  * **Dual-write** - every save writes BOTH ``security`` AND ``open: bool``
    (derived) so rolling back to a pre-Phase-2 binary still reads them
    correctly.
  * **Rollback-shape guard** - a profile written by the new code is
    parseable by a copy of the pre-Phase-2 validator.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from meeting_scribe.server_support import settings_store


@pytest.fixture
def fresh_settings(tmp_path: Path, monkeypatch):
    """Pin settings_store to a per-test JSON file."""
    settings_path = tmp_path / "settings.json"
    monkeypatch.setattr(settings_store, "SETTINGS_OVERRIDE_FILE", settings_path)
    monkeypatch.setattr(settings_store, "_settings_cache", None)
    monkeypatch.setattr(settings_store, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(settings_store, "_legacy_migration_attempted", False)
    return settings_path


_VALID_UUID_OPEN = "11111111-2222-4333-8444-555555555555"
_VALID_UUID_PSK = "22222222-3333-4444-8555-666666666666"


def _read_settings_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ─── dual-read ────────────────────────────────────────────────


def test_dual_read_legacy_open_profile_normalises_to_security_enum(
    fresh_settings,
) -> None:
    """A legacy profile (``open: true``, no ``security`` field) reads
    as ``security="open"`` via :func:`_resolve_wan_profile_security`.
    """
    legacy = {
        "id": _VALID_UUID_OPEN,
        "ssid": "GuestNet",
        "bssid": None,
        "band": "auto",
        "psk_ref": None,
        "open": True,
        "regdomain": "JP",
        "last_seen": None,
    }
    # Bypass the writer so we can place the legacy shape on disk
    # exactly as a pre-Phase-2 binary would have.
    fresh_settings.write_text(json.dumps({"wan_profiles": [legacy]}, indent=2), encoding="utf-8")
    profiles = settings_store._load_wan_profiles()
    assert len(profiles) == 1
    assert settings_store._resolve_wan_profile_security(profiles[0]) == "open"


def test_dual_read_legacy_psk_profile_normalises_to_wpa2_psk(
    fresh_settings,
) -> None:
    legacy = {
        "id": _VALID_UUID_PSK,
        "ssid": "HomeNet",
        "bssid": None,
        "band": "a",
        "psk_ref": "HOME_PSK",
        # No ``open`` and no ``security`` - purest legacy form.
        "regdomain": "JP",
        "last_seen": None,
    }
    fresh_settings.write_text(json.dumps({"wan_profiles": [legacy]}, indent=2), encoding="utf-8")
    profiles = settings_store._load_wan_profiles()
    assert settings_store._resolve_wan_profile_security(profiles[0]) == "wpa2-psk"


def test_dual_read_phase2_security_field_wins(fresh_settings) -> None:
    """When BOTH ``security`` and the legacy ``open`` are present, the
    canonical ``security`` field is authoritative.
    """
    profile = {
        "id": _VALID_UUID_OPEN,
        "ssid": "MixedSchema",
        "psk_ref": None,
        "open": False,  # legacy says protected …
        "security": "open",  # … but Phase-2 says open. Phase 2 wins.
        "band": "auto",
    }
    fresh_settings.write_text(json.dumps({"wan_profiles": [profile]}, indent=2), encoding="utf-8")
    profiles = settings_store._load_wan_profiles()
    assert settings_store._resolve_wan_profile_security(profiles[0]) == "open"


# ─── dual-write ───────────────────────────────────────────────


def test_dual_write_open_emits_both_security_and_open_true(fresh_settings) -> None:
    """Save an OPEN profile and assert BOTH fields land on disk:
    ``security: "open"`` AND ``open: true``. Without the legacy field,
    a rolled-back pre-Phase-2 binary couldn't tell open from PSK.
    """
    settings_store._save_wan_profile(
        {
            "id": _VALID_UUID_OPEN,
            "ssid": "OpenNet",
            "bssid": None,
            "band": "auto",
            "security": "open",
            "psk_ref": None,
            "channel": None,
            "regdomain": None,
            "last_seen": None,
        }
    )
    data = _read_settings_json(fresh_settings)
    written = data["wan_profiles"][0]
    assert written["security"] == "open"
    assert written["open"] is True


@pytest.mark.parametrize(
    "security, expected_open",
    [
        ("open", True),
        ("wpa2-psk", False),
        ("owe", False),
        ("wpa3-sae", False),
        ("wpa-eap", False),
    ],
)
def test_dual_write_open_field_derived_from_security(
    fresh_settings, security: str, expected_open: bool
) -> None:
    """For every security enum value, ``open: bool`` is derived as
    ``security == "open"``. Non-open security types ALL write
    ``open: false`` so a legacy reader treats them as "protected,
    needs psk_ref" - the closest faithful legacy interpretation.
    """
    settings_store._save_wan_profile(
        {
            "id": _VALID_UUID_OPEN,
            "ssid": "Net",
            "security": security,
            "psk_ref": "SOME_REF" if security in ("wpa2-psk", "wpa3-sae", "wpa-eap") else None,
            "band": "auto",
        }
    )
    written = _read_settings_json(fresh_settings)["wan_profiles"][0]
    assert written["security"] == security
    assert written["open"] is expected_open


def test_dual_write_overwrites_inconsistent_legacy_open(fresh_settings) -> None:
    """If the caller passes ``open: False`` alongside ``security: "open"``
    (mixed legacy+new), the writer normalises to ``open: True`` so disk
    never contains an internally-inconsistent shape.
    """
    settings_store._save_wan_profile(
        {
            "id": _VALID_UUID_OPEN,
            "ssid": "Net",
            "security": "open",
            "open": False,  # inconsistent - writer must overwrite
            "psk_ref": None,
            "band": "auto",
        }
    )
    written = _read_settings_json(fresh_settings)["wan_profiles"][0]
    assert written["security"] == "open"
    assert written["open"] is True


# ─── rollback-shape regression ────────────────────────────────


# Re-implement the pre-Phase-2 validator inline so a future change to
# settings_store doesn't accidentally pass through the legacy gate.
def _pre_phase2_validator(profile: dict) -> bool:
    """Exact copy of the Phase-1 ``_is_valid_wan_profile`` predicate
    (modulo the new ``security``/``channel`` field additions, which the
    pre-Phase-2 binary would have ignored as unknown extras)."""
    if not isinstance(profile, dict):
        return False
    if not isinstance(profile.get("id"), str):
        return False
    ssid = profile.get("ssid")
    if not (isinstance(ssid, str) and ssid):
        return False
    psk_ref = profile.get("psk_ref")
    if psk_ref is not None and not isinstance(psk_ref, str):
        return False
    bssid = profile.get("bssid")
    if bssid is not None and not isinstance(bssid, str):
        return False
    band = profile.get("band")
    return not (band is not None and band not in ("auto", "a", "bg"))


def _pre_phase2_security(profile: dict) -> str:
    """How a pre-Phase-2 binary classifies a stored profile.

    It only sees ``open: bool`` (legacy) and ``psk_ref``; ``security``
    is an unknown extra field that the old reader ignores.
    """
    if profile.get("open") is True:
        return "open"
    if profile.get("psk_ref"):
        return "wpa-psk"
    return "ambiguous"


@pytest.mark.parametrize(
    "security, psk_ref, expected_legacy",
    [
        ("open", None, "open"),
        ("wpa2-psk", "HOME_PSK", "wpa-psk"),
    ],
)
def test_rollback_shape_phase2_writes_are_legacy_parseable(
    fresh_settings, security: str, psk_ref: str | None, expected_legacy: str
) -> None:
    """The headline rollback-safety regression test: a profile saved by
    the new code is readable by the pre-Phase-2 validator AND produces
    the right legacy classification.

    Phase 2 only creates ``{open, wpa2-psk}`` (OWE / SAE / EAP are
    parse-only - see admin_wan POST validation). Both of those
    legacy-project unambiguously, so reverting Phase 2 leaves the old
    binary with profiles it can interpret.
    """
    settings_store._save_wan_profile(
        {
            "id": _VALID_UUID_OPEN,
            "ssid": "Net",
            "security": security,
            "psk_ref": psk_ref,
            "band": "auto",
        }
    )
    written = _read_settings_json(fresh_settings)["wan_profiles"][0]
    # The old validator accepts the new shape (additive fields ignored).
    assert _pre_phase2_validator(written)
    # And the old classification is faithful.
    assert _pre_phase2_security(written) == expected_legacy


# ─── new field plumbing ────────────────────────────────────────


def test_save_persists_channel_field(fresh_settings) -> None:
    """The new optional ``channel`` field round-trips through the
    validator + writer + reader. Used by Phase 3's
    channel-coexistence preflight as a last-seen hint.
    """
    settings_store._save_wan_profile(
        {
            "id": _VALID_UUID_OPEN,
            "ssid": "Net",
            "security": "open",
            "psk_ref": None,
            "band": "auto",
            "channel": 44,
        }
    )
    written = _read_settings_json(fresh_settings)["wan_profiles"][0]
    assert written["channel"] == 44
    assert settings_store._load_wan_profiles()[0]["channel"] == 44


def test_validator_rejects_garbage_security(fresh_settings) -> None:
    """Garbage ``security`` value fails validation at write time."""
    with pytest.raises(ValueError, match="malformed wan profile"):
        settings_store._save_wan_profile(
            {
                "id": _VALID_UUID_OPEN,
                "ssid": "Net",
                "security": "wpa42-quantum",
                "psk_ref": None,
                "band": "auto",
            }
        )


def test_validator_rejects_garbage_channel(fresh_settings) -> None:
    """Out-of-range channel is rejected."""
    with pytest.raises(ValueError, match="malformed wan profile"):
        settings_store._save_wan_profile(
            {
                "id": _VALID_UUID_OPEN,
                "ssid": "Net",
                "security": "open",
                "psk_ref": None,
                "band": "auto",
                "channel": 999,  # out of range
            }
        )
