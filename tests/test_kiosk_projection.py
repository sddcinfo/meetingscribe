"""Kiosk projections expose the standalone-display fields: the default
language pair (so the cold idle columns track the configured profile), the
join SSID, and the languages-degraded marker for the button toast.
"""

from __future__ import annotations

import meeting_scribe.routes.kiosk as kiosk
import meeting_scribe.wifi as wifi
from meeting_scribe.speakerphone import api as sp_api


def test_settings_projection_includes_default_pair_and_ssid(monkeypatch) -> None:
    monkeypatch.setattr(
        "meeting_scribe.server_support.settings_store._load_settings_override", lambda: {}
    )
    monkeypatch.setattr(kiosk, "_appliance_pin", lambda: "9416")
    monkeypatch.setattr(wifi, "_admin_ssid", lambda: "Dell Meeting 9416")
    monkeypatch.setattr(sp_api, "_meeting_languages", lambda: ["en", "ja"])

    proj = kiosk._kiosk_settings_projection()

    assert proj["default_language_pair"] == ["en", "ja"]
    assert proj["admin_ssid"] == "Dell Meeting 9416"
    assert "hdmi_status" in proj


def test_speakerphone_projection_flags_languages_degraded(monkeypatch) -> None:
    # No meeting languages configured -> the kiosk toast warns instead of a
    # false "TTS on" confirmation.
    base = {
        "interpretation": {"enabled": True, "room_tts_language": "all", "mic_muted": False},
        "meeting": {"recording": False},
        "meeting_languages": [],
        "last_press": None,
    }
    monkeypatch.setattr(sp_api, "build_state_payload", lambda: base)
    monkeypatch.setattr(
        "meeting_scribe.server_support.settings_store._effective_privacy_mode",
        lambda: False,
        raising=False,
    )
    proj = kiosk._kiosk_speakerphone_projection()
    assert proj["languages_degraded"] is True

    base["meeting_languages"] = ["en", "ja"]
    proj2 = kiosk._kiosk_speakerphone_projection()
    assert proj2["languages_degraded"] is False


def test_speakerphone_projection_flags_tts_no_sink(monkeypatch) -> None:
    # Interpretation is on but no sink will engage: the toast must warn instead
    # of a false "TTS on" (the standalone silent-TTS gap).
    base = {
        "interpretation": {"enabled": True, "room_tts_language": "all", "mic_muted": False},
        "meeting": {"recording": False},
        "meeting_languages": ["en", "ja"],
        "last_press": None,
    }
    monkeypatch.setattr(sp_api, "build_state_payload", lambda: base)
    monkeypatch.setattr(
        "meeting_scribe.server_support.settings_store._effective_privacy_mode",
        lambda: False,
        raising=False,
    )
    monkeypatch.setattr("meeting_scribe.audio.local_sink.should_enable_local_sink", lambda: False)
    assert kiosk._kiosk_speakerphone_projection()["tts_no_sink"] is True

    monkeypatch.setattr("meeting_scribe.audio.local_sink.should_enable_local_sink", lambda: True)
    assert kiosk._kiosk_speakerphone_projection()["tts_no_sink"] is False
