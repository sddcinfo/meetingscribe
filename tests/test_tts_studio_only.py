"""Studio is the only supported TTS voice mode - cloned per-speaker voices
retired (2026-07). Locks down the contract across every layer:

  * ``_effective_tts_voice_mode()`` always returns "studio", even when a
    ``settings.json`` written by an older binary still carries
    ``tts_voice_mode: "cloned"``.
  * ``_do_tts_synthesis`` never populates ``voice_reference`` and renders
    exactly one studio synthesis per segment, regardless of how many
    listeners are attached or what stale ``voice_mode`` value one of
    their in-memory prefs might carry.

WS ``set_voice`` coercion and the admin-route validators are covered in
``tests/test_ws_audio_out.py`` and ``tests/test_admin_audio_api.py`` /
``tests/test_admin_settings_auth.py`` respectively.
"""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np
import pytest

from meeting_scribe.models import TranscriptEvent, TranslationState, TranslationStatus
from meeting_scribe.runtime import state as runtime_state
from meeting_scribe.server_support import settings_store
from meeting_scribe.server_support.sessions import ClientSession
from meeting_scribe.tts import worker as tts_worker

# ── _effective_tts_voice_mode: unconditionally studio ──────────────────


@pytest.fixture
def fresh_settings(tmp_path: Path, monkeypatch):
    """Pin settings_store to a per-test JSON file (mirrors
    test_settings_store_wan_security.fresh_settings)."""
    settings_path = tmp_path / "settings.json"
    monkeypatch.setattr(settings_store, "SETTINGS_OVERRIDE_FILE", settings_path)
    monkeypatch.setattr(settings_store, "_settings_cache", None)
    monkeypatch.setattr(settings_store, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(settings_store, "_legacy_migration_attempted", False)
    return settings_path


def test_effective_tts_voice_mode_ignores_persisted_cloned(fresh_settings: Path) -> None:
    """A settings.json with a legacy ``cloned`` override must not be
    honored - studio is the only supported mode."""
    import json

    fresh_settings.write_text(json.dumps({"tts_voice_mode": "cloned", "tts_enabled": True}))
    assert settings_store._effective_tts_voice_mode() == "studio"


def test_effective_tts_voice_mode_studio_with_no_override(fresh_settings: Path) -> None:
    assert settings_store._effective_tts_voice_mode() == "studio"


def test_effective_tts_voice_mode_studio_with_explicit_studio(fresh_settings: Path) -> None:
    import json

    fresh_settings.write_text(json.dumps({"tts_voice_mode": "studio"}))
    assert settings_store._effective_tts_voice_mode() == "studio"


# ── _do_tts_synthesis: never clones, renders once per segment ──────────


class _FakeMeeting:
    meeting_id = "tts-studio-only-test"


class _FakeStorage:
    def __init__(self, base: Path) -> None:
        self._base = base

    def _meeting_dir(self, meeting_id: str) -> Path:
        return self._base


class _FakeTTSBackend:
    available = True

    def __init__(self) -> None:
        self.synth_calls: list[dict] = []

    def choose_url_for_request(self):
        return None

    async def synthesize_stream(self, **kwargs):
        self.synth_calls.append(kwargs)
        yield np.ones(240, dtype=np.float32)

    def get_voice(self, speaker_id: str):
        # Cloned per-speaker voices are retired - the worker must never
        # call this. Raising makes an accidental regression fail loudly.
        raise AssertionError("get_voice must never be called - cloned retired")


def _make_event(target_language: str = "en") -> TranscriptEvent:
    now = time.monotonic()
    return TranscriptEvent(
        segment_id="tts-studio-only-seg",
        revision=1,
        is_final=True,
        start_ms=0,
        end_ms=1000,
        language="ja",
        text="source",
        translation=TranslationState(
            status=TranslationStatus.DONE,
            text="Hello world",
            target_language=target_language,
            completed_at=now,
        ),
        utterance_end_at=now,
    )


@pytest.fixture(autouse=True)
def _isolate_tts_state(tmp_path: Path):
    saved_clients = set(runtime_state._audio_out_clients)
    saved_prefs = dict(runtime_state._audio_out_prefs)
    saved_backend = runtime_state.tts_backend
    saved_meeting = runtime_state.current_meeting
    saved_storage = runtime_state.storage
    saved_gate = runtime_state.tts_dispatch_gate
    saved_in_flight = runtime_state.tts_in_flight

    runtime_state._audio_out_clients.clear()
    runtime_state._audio_out_prefs.clear()
    runtime_state.current_meeting = _FakeMeeting()
    runtime_state.storage = _FakeStorage(tmp_path)
    runtime_state.tts_dispatch_gate = None
    runtime_state.tts_in_flight = 0
    runtime_state.metrics.reset()

    yield

    runtime_state._audio_out_clients.clear()
    runtime_state._audio_out_clients.update(saved_clients)
    runtime_state._audio_out_prefs.clear()
    runtime_state._audio_out_prefs.update(saved_prefs)
    runtime_state.tts_backend = saved_backend
    runtime_state.current_meeting = saved_meeting
    runtime_state.storage = saved_storage
    runtime_state.tts_dispatch_gate = saved_gate
    runtime_state.tts_in_flight = saved_in_flight


@pytest.mark.asyncio
async def test_do_tts_synthesis_never_clones_and_renders_once(monkeypatch) -> None:
    """Two listeners want the same target language; one carries a stale
    "cloned" pref in memory (e.g. a connection from before a hot-reload).
    The worker must still synthesize studio exactly once and must never
    populate voice_reference."""
    backend = _FakeTTSBackend()
    runtime_state.tts_backend = backend

    sent: list[tuple[str, str]] = []

    async def _fake_send(audio, target_lang, voice_mode, event, speaker_id):
        sent.append((target_lang, voice_mode))
        return 1

    monkeypatch.setattr(tts_worker, "_send_audio_to_listeners", _fake_send)

    ws_studio, ws_stale_cloned = object(), object()
    runtime_state._audio_out_clients.add(ws_studio)
    runtime_state._audio_out_clients.add(ws_stale_cloned)
    runtime_state._audio_out_prefs[ws_studio] = ClientSession(
        preferred_language="en",
        voice_mode="studio",
        send_audio=True,
    )
    runtime_state._audio_out_prefs[ws_stale_cloned] = ClientSession(
        preferred_language="en",
        voice_mode="cloned",  # stale value from before the fix - must not matter
        send_audio=True,
    )

    event = _make_event("en")
    deadline = time.monotonic() + 30.0
    await tts_worker._do_tts_synthesis(event, "speaker-1", deadline)

    assert len(backend.synth_calls) == 1
    assert backend.synth_calls[0]["voice_reference"] is None
    assert backend.synth_calls[0]["studio_voice"] == "aiden"  # EN studio voice, unchanged
    assert sent == [("en", "studio")]


@pytest.mark.asyncio
async def test_do_tts_synthesis_renders_once_per_target_language_only(monkeypatch) -> None:
    """A listener on a different target language must not trigger a
    second synthesis for this segment's target."""
    backend = _FakeTTSBackend()
    runtime_state.tts_backend = backend

    sent: list[tuple[str, str]] = []

    async def _fake_send(audio, target_lang, voice_mode, event, speaker_id):
        sent.append((target_lang, voice_mode))
        return 1

    monkeypatch.setattr(tts_worker, "_send_audio_to_listeners", _fake_send)

    ws_en, ws_ja = object(), object()
    runtime_state._audio_out_clients.add(ws_en)
    runtime_state._audio_out_clients.add(ws_ja)
    runtime_state._audio_out_prefs[ws_en] = ClientSession(
        preferred_language="en", voice_mode="studio", send_audio=True
    )
    runtime_state._audio_out_prefs[ws_ja] = ClientSession(
        preferred_language="ja", voice_mode="studio", send_audio=True
    )

    event = _make_event("en")
    deadline = time.monotonic() + 30.0
    await tts_worker._do_tts_synthesis(event, "speaker-1", deadline)

    assert len(backend.synth_calls) == 1
    assert sent == [("en", "studio")]
