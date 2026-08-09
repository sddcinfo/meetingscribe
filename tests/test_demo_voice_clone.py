"""POST /api/demo/voice-clone - extended contract for the 2026-05 uplift.

The standalone voice-clone demo grew a "Also speak this in…" tile grid
that re-synthesizes one recording in many target languages. To make
that flow correct without re-running ASR or accidentally inverting the
translation pair when source==target, the handler now accepts two
optional body fields:

  * ``source_language`` - when set, the CJK-density auto-detect AND the
    legacy same-language force-swap are both bypassed. Required by the
    tile flow: the client knows the source language from the first
    call's response and pins it across follow-up calls.
  * ``skip_translate`` - when truthy (and ``text`` is non-empty),
    translate is bypassed and ``text`` flows straight to TTS. Also
    implied when ``source_language == target_language`` (the
    "synthesize the original in your own voice" path).

The legacy single-shot behavior (no source_language, force-swap) is
preserved for callers that don't pass the new fields.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient


def _voice_pcm_b64(n_samples: int = 16000) -> str:
    """A short, valid s16le 16 kHz PCM buffer, base64-encoded.

    The handler requires at least 8000 samples (0.5 s) to accept the
    voice reference. 1 s of silence is plenty and keeps the test
    payload small.
    """
    import base64

    pcm = np.zeros(n_samples, dtype=np.int16)
    return base64.b64encode(pcm.tobytes()).decode()


class _StubTranslate:
    """Returns ``"<src>:<tgt>:<text>"`` so tests can verify which
    language pair the handler asked for."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    async def translate(self, text: str, src: str, tgt: str) -> str:
        self.calls.append((text, src, tgt))
        return f"{src}:{tgt}:{text}"


class _StubTTS:
    available = True

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def synthesize(self, *, text: str, language: str, voice_reference) -> np.ndarray:
        self.calls.append({"text": text, "language": language})
        # Return 100 samples of silence - the handler only needs an
        # iterable that base64-encodes; no decoder is exercised.
        return np.zeros(100, dtype=np.float32)


@pytest.fixture
def app_with_stubs(monkeypatch):
    from meeting_scribe.routes import views as views_routes
    from meeting_scribe.runtime import state as runtime_state

    translate = _StubTranslate()
    tts = _StubTTS()
    monkeypatch.setattr(runtime_state, "translate_backend", translate, raising=False)
    monkeypatch.setattr(runtime_state, "tts_backend", tts, raising=False)

    app = FastAPI()
    app.include_router(views_routes.router)
    return app, translate, tts


# ── Source-language override ─────────────────────────────────────────


def test_explicit_source_language_disables_same_language_swap(app_with_stubs):
    """Legacy behavior: when source_language is auto-detected and the
    caller's target matches it, the handler force-swaps the target so
    the demo always returns a translation pair. New flag overrides
    that - passing an explicit ``source_language`` tells the handler
    the caller already knows what they want."""
    app, translate, _tts = app_with_stubs
    audio_b64 = _voice_pcm_b64()

    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/demo/voice-clone",
            json={
                "audio_b64": audio_b64,
                "text": "Hello world",  # detect-as-EN
                "source_language": "en",  # explicit - no swap
                "target_language": "en",  # same as source
            },
        )
    assert resp.status_code == 200
    data = resp.json()
    # source/target both EN - and translate is skipped per the
    # source==target rule, so translated_text falls back to the
    # original text (NOT a JA translation as the swap would have
    # produced).
    assert data["source_language"] == "en"
    assert data["target_language"] == "en"
    assert data["translated_text"] == "Hello world"
    # The stub translate backend must NOT have been called - the
    # whole point of source==target is "don't translate, just TTS".
    assert translate.calls == []


def test_legacy_no_source_language_still_force_swaps(app_with_stubs):
    """Regression guard for the legacy single-shot demo path. A caller
    that doesn't pass source_language still gets the old force-swap
    behavior (target flips to the opposite language when it matches
    the auto-detected source). Without this, single-shot callers
    would silently change semantics."""
    app, translate, _tts = app_with_stubs
    audio_b64 = _voice_pcm_b64()

    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/demo/voice-clone",
            json={
                "audio_b64": audio_b64,
                "text": "Hello world",  # detected as EN
                "target_language": "en",  # collides with detected src
            },
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data["source_language"] == "en"
    # Legacy swap: target flipped to JA.
    assert data["target_language"] == "ja"
    # Translate IS called (en→ja).
    assert translate.calls == [("Hello world", "en", "ja")]


# ── skip_translate / source==target ──────────────────────────────────


def test_same_language_replay_skips_translate(app_with_stubs):
    """Tile click for the source language: source==target,
    translate is bypassed, translated_text mirrors the original.
    No translate-backend hit."""
    app, translate, tts = app_with_stubs
    audio_b64 = _voice_pcm_b64()

    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/demo/voice-clone",
            json={
                "audio_b64": audio_b64,
                "text": "Konnichiwa",
                "source_language": "ja",
                "target_language": "ja",
            },
        )
    data = resp.json()
    assert resp.status_code == 200
    assert data["source_language"] == "ja"
    assert data["target_language"] == "ja"
    assert data["translated_text"] == "Konnichiwa"
    assert translate.calls == []
    # TTS still runs - that is exactly the point ("speak the original
    # in your cloned voice").
    assert len(tts.calls) == 1
    assert tts.calls[0]["language"] == "ja"


def test_explicit_skip_translate_bypasses_backend(app_with_stubs):
    """Same as above but using the explicit ``skip_translate`` flag
    rather than source==target. Useful for callers that want to
    synthesize pre-translated text - e.g. a CMS that already has the
    target-language string and only needs the cloned-voice TTS."""
    app, translate, tts = app_with_stubs
    audio_b64 = _voice_pcm_b64()

    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/demo/voice-clone",
            json={
                "audio_b64": audio_b64,
                "text": "Bonjour",
                "source_language": "fr",
                "target_language": "fr",
                "skip_translate": True,
            },
        )
    data = resp.json()
    assert resp.status_code == 200
    assert translate.calls == []
    assert data["translated_text"] == "Bonjour"
    assert tts.calls[0]["text"] == "Bonjour"


# ── Multi-target loop ────────────────────────────────────────────────


def test_multi_target_loop_one_recording_three_languages(app_with_stubs):
    """The "Also speak in…" tile flow: one recording, the same
    original text, three different target languages. Each call uses
    the explicit source_language so no force-swap interferes."""
    app, translate, tts = app_with_stubs
    audio_b64 = _voice_pcm_b64()

    with TestClient(app, base_url="http://test") as client:
        outputs: list[dict[str, Any]] = []
        for tgt in ("ja", "ko", "fr"):
            resp = client.post(
                "/api/demo/voice-clone",
                json={
                    "audio_b64": audio_b64,
                    "text": "Hello team",
                    "source_language": "en",
                    "target_language": tgt,
                },
            )
            assert resp.status_code == 200
            outputs.append(resp.json())

    # Three distinct translations (the stub backend tags by pair).
    translated = [o["translated_text"] for o in outputs]
    assert translated == [
        "en:ja:Hello team",
        "en:ko:Hello team",
        "en:fr:Hello team",
    ]
    # Translate ran exactly once per target language - ASR did NOT
    # re-run (no ASR backend was wired; if the handler had attempted
    # ASR the request would have 502'd because state.config.asr_vllm_url
    # isn't reachable from the test).
    assert translate.calls == [
        ("Hello team", "en", "ja"),
        ("Hello team", "en", "ko"),
        ("Hello team", "en", "fr"),
    ]
    # Each TTS call used the correct target language.
    assert [c["language"] for c in tts.calls] == ["ja", "ko", "fr"]


# ── Defensive: malformed input still rejected cleanly ────────────────


def test_missing_audio_returns_400(app_with_stubs):
    app, _t, _tts = app_with_stubs
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/demo/voice-clone", json={"text": "hi"})
    assert resp.status_code == 400


def test_short_audio_returns_400(app_with_stubs):
    """Voice reference of <0.5 s is rejected - the cloning backend
    needs at least 8000 samples to extract a stable speaker
    embedding. Tile flow re-posts the original audio_b64 from the
    client, so this guard still applies on every call."""
    app, _t, _tts = app_with_stubs
    short_b64 = _voice_pcm_b64(n_samples=1000)  # 1000/16000 = 62 ms
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/demo/voice-clone",
            json={"audio_b64": short_b64, "text": "hi", "target_language": "ja"},
        )
    assert resp.status_code == 400
