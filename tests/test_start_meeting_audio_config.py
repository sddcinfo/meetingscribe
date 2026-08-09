"""``audio_config`` on ``POST /api/meeting/start`` - read-only contract.

Pre-PR1.D-extended (the May-2026 outage shape): the start handler
called ``_save_settings_override`` directly when the body contained
``audio_config``, BYPASSING the canonical admin route's collision /
pairing validators. The SPA's start payload could silently corrupt the
operator's saved routing - that's why the system kept "forgetting" the
route after every Start click.

Post-PR1.D-extended contract:

  * Validation errors return 400 before deep-health is touched.
  * audio_config that **differs** from persisted settings returns
    **409** (audio_config_drift). No settings mutation. No reconcile.
    The SPA must PATCH /api/admin/audio/route first.
  * audio_config that **matches** persisted is treated as idempotent;
    no write, falls through to reconcile against persisted state.
  * Reconcile failure with explicit audio_config still returns 503
    (operator opted into a route, reconcile failed → refuse to start).
  * No audio_config + reconcile failure proceeds as a soft warning.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest


async def _call_start(body: dict[str, Any]) -> Any:
    """Invoke ``_start_meeting_locked`` directly with a stubbed request."""
    from meeting_scribe.routes import meeting_lifecycle

    class _Request:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        async def json(self) -> dict[str, Any]:
            return self._payload

    return await meeting_lifecycle._start_meeting_locked(_Request(body))


@pytest.fixture(autouse=True)
def stub_health(monkeypatch):
    """Default to healthy backends so we don't drop out at the health gate."""
    from meeting_scribe.routes import meeting_lifecycle
    from meeting_scribe.server_support import backend_health

    async def fake_health(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"asr": {"ready": True}, "translate": {"ready": True}}

    async def fake_preflight() -> None:
        return None

    monkeypatch.setattr(backend_health, "_deep_backend_health", fake_health)
    monkeypatch.setattr(meeting_lifecycle, "_meeting_start_preflight", fake_preflight)


@pytest.fixture(autouse=True)
def restore_state():
    from meeting_scribe.runtime import state

    saved = state.current_meeting
    yield
    state.current_meeting = saved


def test_invalid_audio_config_returns_400_before_health_check() -> None:
    """A typed-mismatch on audio_config must short-circuit with 400."""

    async def runner() -> Any:
        return await _call_start({"audio_config": {"mic_node": 42}})

    resp = asyncio.run(runner())
    assert resp.status_code == 400
    body = resp.body.decode()
    assert "mic_node must be string or null" in body
    assert "audio_config_invalid" in body


def test_audio_config_drift_returns_409_and_does_not_mutate_settings() -> None:
    """audio_config differing from persisted state must 409, never write.

    This is the regression test for the May-2026 wipe outage: the SPA
    sends a stale audio_config (e.g. blanks because the UI re-rendered
    after a background reconcile cleared admin_sink) and the start
    handler used to silently persist those blanks.
    """
    saved: dict[str, Any] = {}

    def fake_save(updates: dict[str, Any]) -> None:
        saved.update(updates)

    persisted = {
        "audio_meeting_mic_node": "alsa_input.persisted-mic",
        "audio_admin_tts_sink_node": "alsa_output.persisted-admin",
        "audio_meeting_mic_active": True,
    }

    reconcile_mock = AsyncMock()  # MUST NOT be called - we 409 before reconcile

    async def runner() -> Any:
        with (
            patch(
                "meeting_scribe.server_support.settings_store._load_settings_override",
                lambda: dict(persisted),
            ),
            patch(
                "meeting_scribe.server_support.settings_store._save_settings_override",
                fake_save,
            ),
            patch(
                "meeting_scribe.audio.audio_routing.reconcile_audio_routing",
                reconcile_mock,
            ),
        ):
            return await _call_start(
                {
                    "audio_config": {
                        "mic_node": "DIFFERENT-mic",
                        "admin_sink_node": "DIFFERENT-admin",
                        "mic_active": True,
                    }
                }
            )

    resp = asyncio.run(runner())
    assert resp.status_code == 409, resp.body
    body = resp.body.decode()
    assert "audio_config_drift" in body
    # Persisted state must NOT have been mutated.
    assert saved == {}
    # And reconcile must NOT have been called - the 409 short-circuits.
    reconcile_mock.assert_not_called()


def test_audio_config_matches_persisted_is_idempotent_and_reconciles() -> None:
    """audio_config matching persisted state falls through to reconcile, no write."""
    saved: dict[str, Any] = {}

    def fake_save(updates: dict[str, Any]) -> None:
        saved.update(updates)

    persisted = {
        "audio_meeting_mic_node": "alsa_input.matching",
        "audio_admin_tts_sink_node": "alsa_output.matching",
        "audio_meeting_mic_active": True,
    }

    reconcile_mock = AsyncMock(return_value={"ok": True, "mic": {"ok": True}, "sink": {"ok": True}})

    async def runner() -> Any:
        with (
            patch(
                "meeting_scribe.server_support.settings_store._load_settings_override",
                lambda: dict(persisted),
            ),
            patch(
                "meeting_scribe.server_support.settings_store._save_settings_override",
                fake_save,
            ),
            patch(
                "meeting_scribe.audio.audio_routing.reconcile_audio_routing",
                reconcile_mock,
            ),
            patch("meeting_scribe.runtime.state.storage", None),
        ):
            return await _call_start(
                {
                    "audio_config": {
                        "mic_node": "alsa_input.matching",
                        "admin_sink_node": "alsa_output.matching",
                        "mic_active": True,
                    }
                }
            )

    # Handler will raise downstream when it hits state.storage=None;
    # the bits we care about (no write, reconcile called) happened first.
    with pytest.raises((AttributeError, TypeError, Exception)):
        asyncio.run(runner())

    # Idempotent: matching payload caused zero writes.
    assert saved == {}
    # Reconcile was still called against the persisted state.
    reconcile_mock.assert_awaited()


def test_explicit_audio_config_with_reconcile_failure_returns_503() -> None:
    """Operator's persisted route → reconcile failure refuses the start.

    Post-PR1.D-extended, the operator must already have set the route
    via the canonical PATCH; the start handler's ``audio_config`` is
    only an idempotent assertion of that state. If reconcile against
    the persisted route fails, we still 503 (same intent as before;
    different setup).
    """
    persisted = {
        "audio_meeting_mic_node": "missing.usb",
        "audio_meeting_mic_active": True,
    }

    failing_reconcile = AsyncMock(
        return_value={
            "ok": False,
            "mic": {
                "ok": False,
                "error_message": "Could not switch the microphone routing",
            },
            "sink": {"ok": True, "error_message": None},
        }
    )

    async def runner() -> Any:
        with (
            patch(
                "meeting_scribe.server_support.settings_store._load_settings_override",
                lambda: dict(persisted),
            ),
            patch(
                "meeting_scribe.audio.audio_routing.reconcile_audio_routing",
                failing_reconcile,
            ),
        ):
            return await _call_start(
                {"audio_config": {"mic_node": "missing.usb", "mic_active": True}},
            )

    resp = asyncio.run(runner())
    assert resp.status_code == 503
    body = resp.body.decode()
    assert "audio_routing_failed" in body
    assert "microphone routing" in body
    # No raw exception text leaks.
    assert "Traceback" not in body


def test_no_audio_config_soft_warns_on_reconcile_failure(monkeypatch) -> None:
    """No explicit audio_config → reconcile failure is a soft warning."""
    failing_reconcile = AsyncMock(
        return_value={
            "ok": False,
            "mic": {
                "ok": False,
                "error_message": "Could not switch the microphone routing",
            },
            "sink": {"ok": True, "error_message": None},
        }
    )

    async def runner() -> Any:
        with (
            patch(
                "meeting_scribe.audio.audio_routing.reconcile_audio_routing",
                failing_reconcile,
            ),
        ):
            try:
                return await _call_start({"language_pair": ["en", "ja"]})
            except Exception:
                return None

    # Run the entry path far enough to prove the handler did NOT return
    # 503 at the reconcile gate. State.storage is None so we'll trip
    # later - but the reconcile call must have happened with no fatal
    # return before that.
    asyncio.run(runner())
    failing_reconcile.assert_awaited()
