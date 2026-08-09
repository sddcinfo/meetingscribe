"""Speakerphone TTS on/off intent: the daemon path applies without a cookie,
sets both flags, and surfaces rejections.

Two stacked root causes of "TTS unreliable" are pinned here:

  1. The old daemon path built a synthetic Request and called the cookie-gated
     route handler, which re-ran the admin guard and returned 403, so the press
     silently no-op'd. ``apply_interpretation_core`` is callable WITHOUT a
     cookie (authorized by the UDS transport), so the press takes effect.
  2. Audible room/GB10 TTS is gated by ``tts_enabled`` (separate from
     ``interpretation_enabled``); the daemon never set it. ``apply_tts_on`` /
     ``apply_tts_off`` now set both flags atomically and drive the listener
     reconcile.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

import meeting_scribe.routes.admin_audio as admin_audio
import meeting_scribe.speakerphone.api as sp_api
from meeting_scribe.audio import local_sink
from meeting_scribe.audio.local_sink import SETTINGS_TTS_ENABLED
from meeting_scribe.runtime import state


@pytest.fixture
def settings_store(monkeypatch):
    """In-memory settings override shared across the modules under test."""
    store: dict = {}

    def _load() -> dict:
        return dict(store)

    def _save(updates: dict) -> None:
        store.update(updates)

    for mod in (sp_api, admin_audio, local_sink):
        monkeypatch.setattr(mod, "_load_settings_override", _load, raising=False)
        monkeypatch.setattr(mod, "_save_settings_override", _save, raising=False)
    monkeypatch.setattr(
        "meeting_scribe.server_support.settings_store._load_settings_override", _load
    )
    monkeypatch.setattr(
        "meeting_scribe.server_support.settings_store._save_settings_override", _save
    )
    return store


# ── 1. The core applies without a cookie (regression for the 403 bug) ──


@pytest.mark.asyncio
async def test_interpretation_core_applies_without_cookie(settings_store, monkeypatch) -> None:
    """The cookie-auth-free core takes a parsed body and never runs the admin
    guard, so the UDS-authorized daemon path no longer 403s."""
    monkeypatch.setattr(admin_audio, "_apply_interpretation_live", AsyncMock())
    monkeypatch.setattr(admin_audio, "_interpretation_payload", lambda: {"ok": True})
    monkeypatch.setattr(admin_audio, "_validate_admin_room_collision", lambda **_: None)
    monkeypatch.setattr(
        "meeting_scribe.server_support.settings_store._effective_interpretation_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        "meeting_scribe.server_support.settings_store._effective_interpretation_last_room_tts_language",
        lambda: "all",
    )

    resp = await admin_audio.apply_interpretation_core({"enabled": True})

    assert resp.status_code == 200  # would be 403 via the old route-handler path
    assert settings_store.get("interpretation_enabled") is True


# ── 2. tts_on/tts_off set both flags + route the right intent ──


@pytest.mark.asyncio
async def test_tts_on_sets_enabled_flag_and_routes_intent(settings_store, monkeypatch) -> None:
    captured: list[dict] = []

    async def fake_core(body):
        captured.append(dict(body))
        return MagicMock(status_code=200, body=b"{}")

    monkeypatch.setattr(admin_audio, "apply_interpretation_core", fake_core)
    monkeypatch.setattr(sp_api, "build_state_payload", lambda: {"interpretation": {}})
    monkeypatch.setattr(sp_api, "_meeting_languages", lambda: ["en", "ja"])

    await sp_api.apply_tts_on()

    assert settings_store.get(SETTINGS_TTS_ENABLED) is True
    assert captured == [{"enabled": True}]


@pytest.mark.asyncio
async def test_tts_off_clears_flag_and_routes_intent(settings_store, monkeypatch) -> None:
    settings_store[SETTINGS_TTS_ENABLED] = True
    captured: list[dict] = []

    async def fake_core(body):
        captured.append(dict(body))
        return MagicMock(status_code=200, body=b"{}")

    monkeypatch.setattr(admin_audio, "apply_interpretation_core", fake_core)
    monkeypatch.setattr(sp_api, "build_state_payload", lambda: {"interpretation": {}})
    monkeypatch.setattr(sp_api, "_meeting_languages", lambda: ["en", "ja"])

    await sp_api.apply_tts_off()

    assert settings_store.get(SETTINGS_TTS_ENABLED) is False
    assert captured == [{"enabled": False}]


# ── 3. tts_off, with the flag cleared, purges the local-sink listener ──


@pytest.mark.asyncio
async def test_tts_off_reconcile_purges_local_sink_listener(settings_store, monkeypatch) -> None:
    # A listener is live (TTS had been on with a configured admin sink).
    settings_store.update({SETTINGS_TTS_ENABLED: True, "audio_admin_tts_sink_node": "headset.sink"})
    listener = local_sink.LocalSinkListener(target_node="headset.sink")
    monkeypatch.setattr(state, "_audio_out_clients", {listener})
    monkeypatch.setattr(state, "_audio_out_prefs", {listener: object()})

    # The core's reconcile step runs ensure_local_sink_listener_registered with
    # the (now persisted) settings; tts_off has already cleared tts_enabled, so
    # should_enable_local_sink() is False and the listener is purged.
    async def fake_core(body):
        local_sink.ensure_local_sink_listener_registered()
        return MagicMock(status_code=200, body=b"{}")

    monkeypatch.setattr(admin_audio, "apply_interpretation_core", fake_core)
    monkeypatch.setattr(sp_api, "build_state_payload", lambda: {"interpretation": {}})
    monkeypatch.setattr(sp_api, "_meeting_languages", lambda: ["en", "ja"])

    await sp_api.apply_tts_off()

    assert listener not in state._audio_out_clients
    assert local_sink.should_enable_local_sink() is False


# ── mic-mute state is read from the real flag (state.mic_input_muted) ──


def test_state_payload_reports_real_mic_mute_flag(settings_store, monkeypatch) -> None:
    """The speakerphone payload must reflect ``state.mic_input_muted`` (the flag
    the mic handler actually sets), not the never-assigned ``state.mic_muted``;
    otherwise the SP325 mute LED never lights and the toast lies."""
    monkeypatch.setattr(state, "mic_input_muted", True, raising=False)
    monkeypatch.setattr(state, "mic_muted", False, raising=False)
    assert sp_api.build_state_payload()["interpretation"]["mic_muted"] is True

    monkeypatch.setattr(state, "mic_input_muted", False, raising=False)
    assert sp_api.build_state_payload()["interpretation"]["mic_muted"] is False


# ── 4. A rejected change surfaces action_rejected + the kiosk projection ──


@pytest.mark.asyncio
async def test_rejection_surfaces_action_rejected_and_kiosk_toast(
    settings_store, monkeypatch
) -> None:
    async def fake_core(body):
        return MagicMock(status_code=422, body=b'{"error":"admin_room_collision"}')

    monkeypatch.setattr(admin_audio, "apply_interpretation_core", fake_core)
    monkeypatch.setattr(
        "meeting_scribe.server_support.admin_notifications.put_notification",
        lambda *a, **k: None,
    )

    # Let the real build_state_payload run so last_press (set below) flows
    # through to the kiosk projection.
    payload = await sp_api.apply_tts_on()
    assert payload["action_rejected"]["reason"] == "interpretation change rejected"

    # The daemon records the rejected press; the kiosk projection forwards it so
    # the on-screen toast can render the error instead of a false confirmation.
    from meeting_scribe.routes.kiosk import _kiosk_speakerphone_projection

    sp_api.record_press(
        "413c:8223", "phone", "short", action="tts_on", status="rejected", reason="boom"
    )
    monkeypatch.setattr(
        "meeting_scribe.server_support.settings_store._effective_privacy_mode",
        lambda: False,
        raising=False,
    )
    proj = _kiosk_speakerphone_projection()
    assert proj["last_press"]["status"] == "rejected"
    assert proj["last_press"]["action"] == "tts_on"
