"""Shared business logic for the public + internal speakerphone routes.

Both ``routes/admin_speakerphone.py`` (cookie-auth, GUI-facing) and
``routes/internal_speakerphone.py`` (UDS-only, daemon-facing) call into
these functions. Keeping the logic here means the two routers stay
mechanical and the behavior is provably the same.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from typing import Any

from meeting_scribe.runtime import state
from meeting_scribe.server_support.settings_store import (
    _effective_interpretation_enabled,
    _effective_interpretation_last_room_tts_language,
    _load_settings_override,
    _save_settings_override,
)
from meeting_scribe.speakerphone import discovery, mapping

logger = logging.getLogger(__name__)

# Window after a meeting starts during which a speakerphone record-toggle that
# would STOP it is treated as the SP325 LED-echo (a phantom Teams press the
# firmware emits when the off-hook/recording LED changes), not a real press.
# The echo is observed ~1 s after start; 3 s leaves margin for state-poll
# jitter while staying far below any deliberate start-then-stop.
_RECORD_TOGGLE_START_GUARD_S = 3.0


# In-memory snapshot of the most recent button press across all
# connected devices. Updated by the daemon via the internal "press"
# endpoint and surfaced verbatim in the public state payload so the
# GUI can flash the matching row.
_LAST_PRESS: dict[str, Any] | None = None


# ── State payload ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class _InterpretationView:
    enabled: bool
    room_tts_language: str
    admin_tts_language: str
    last_active_room_tts_language: str
    mic_muted: bool


def _read_interpretation_view() -> _InterpretationView:
    settings = _load_settings_override()
    return _InterpretationView(
        enabled=_effective_interpretation_enabled(),
        room_tts_language=str(settings.get("room_tts_language", "all")),
        admin_tts_language=str(
            settings.get("admin_tts_language", settings.get("local_sink_language", "en")),
        ),
        last_active_room_tts_language=_effective_interpretation_last_room_tts_language(),
        # The live soft-mute flag is ``state.mic_input_muted`` (set by the mic
        # handler, read by the capture path and the admin payload). This used to
        # read ``state.mic_muted``, which is never assigned, so the speakerphone
        # payload always reported unmuted: the SP325 mute LED never lit and the
        # kiosk toast always said "Microphone on" even while muted.
        mic_muted=bool(getattr(state, "mic_input_muted", False)),
    )


def _meeting_languages() -> list[str]:
    """Resolve the active meeting's language pair.

    Reads from the persisted settings overrides. The exact key has
    drifted over time - try a few known names and fall back to the
    default profile in the mapping document so a fresh install still
    has something to cycle through.
    """
    settings = _load_settings_override()
    for key in ("meeting_languages", "participant_languages"):
        val = settings.get(key)
        if isinstance(val, list) and val:
            return [str(code) for code in val if isinstance(code, str)]
    # Fall back to the default-profile languages in the mapping doc.
    doc = mapping.load()
    profile = doc.get("default_meeting_profile", {})
    langs = profile.get("languages")
    if isinstance(langs, list):
        return [str(c) for c in langs if isinstance(c, str)]
    return []


def _recording_state() -> dict[str, Any]:
    meeting = getattr(state, "current_meeting", None)
    if meeting is None:
        return {"recording": False, "meeting_id": None}
    return {
        "recording": True,
        "meeting_id": getattr(meeting, "meeting_id", None),
    }


def build_state_payload() -> dict[str, Any]:
    """Build the response body for ``GET /…/speakerphone/state``.

    Same shape from both the public and internal endpoints (the
    daemon-only field ``interpretation_last_room_tts_language`` is
    included in the interpretation block so both surfaces share the
    schema; the GUI just doesn't render it directly).
    """
    doc = mapping.load()
    etag = mapping.compute_etag(doc)
    interp = _read_interpretation_view()
    return {
        "etag": etag,
        "mapping": doc,
        # Catalog keys (vid:pid) for speakerphones the kernel currently
        # sees on the USB bus. The mapping doc carries every known model
        # so the GUI must filter on this when rendering the device list,
        # otherwise the Hardware tab would claim a catalog device is
        # connected when nothing is plugged in.
        "present_devices": discovery.list_present_device_keys(),
        "interpretation": {
            "enabled": interp.enabled,
            "room_tts_language": interp.room_tts_language,
            "admin_tts_language": interp.admin_tts_language,
            "last_active_room_tts_language": interp.last_active_room_tts_language,
            "mic_muted": interp.mic_muted,
        },
        "meeting": _recording_state(),
        "meeting_languages": _meeting_languages(),
        "last_press": dict(_LAST_PRESS) if _LAST_PRESS else None,
        "as_of": time.time(),
    }


def record_press(
    device_key: str,
    button: str,
    press_kind: str,
    *,
    action: str | None = None,
    status: str = "ok",
    reason: str | None = None,
) -> None:
    """Record a button-press + action outcome so the GUI/kiosk can react.

    ``status`` is ``ok``/``rejected``/``failed``; the kiosk renders a
    truthful confirmation/error toast from it (this replaced the old
    spoken feedback). ``action`` is the dispatched action name (e.g.
    ``tts_cycle``); ``reason`` carries a short failure/rejection note.
    """
    global _LAST_PRESS
    _LAST_PRESS = {
        "device_key": device_key,
        "button": button,
        "press_kind": press_kind,
        "action": action,
        "status": status,
        "reason": reason,
        "at": time.time(),
    }


# ── Interpretation pass-throughs ────────────────────────────────────────


async def _run_interpretation_core(body: dict[str, Any]) -> str | None:
    """Apply an interpretation body through the canonical core and surface
    any rejection.

    Calls ``admin_audio.apply_interpretation_core`` DIRECTLY (the
    cookie-auth-free core), authorized by the UDS transport. The daemon used
    to build a synthetic Request and call the route handler, which re-ran the
    admin-cookie guard and returned 403, so every interpretation/TTS button
    press silently no-op'd. Returns a short rejection reason string when the
    core refused the change (422 collision / pairing-conflict), else ``None``.
    """
    from meeting_scribe.routes.admin_audio import apply_interpretation_core
    from meeting_scribe.server_support import admin_notifications

    response = await apply_interpretation_core(body)
    if getattr(response, "status_code", 200) < 400:
        return None
    body_text = ""
    body_attr = getattr(response, "body", None)
    if isinstance(body_attr, (bytes, bytearray)):
        try:
            body_text = body_attr.decode("utf-8", errors="replace")
        except Exception:
            body_text = ""
    logger.warning(
        "speakerphone: interpretation change rejected by canonical core (status=%s body=%s)",
        response.status_code,
        body_text[:300],
    )
    admin_notifications.put_notification(
        "speakerphone_interpretation_rejected",
        requested=body,
        handler_status=response.status_code,
        handler_body=body_text[:300],
        hint=(
            "A speakerphone button press tried to change interpretation "
            "settings but the canonical handler rejected the change. "
            "Review the audio-route conflict and retry."
        ),
    )
    return "interpretation change rejected"


def _payload_with_outcome(rejected_reason: str | None) -> dict[str, Any]:
    """State payload plus the daemon-facing outcome markers: ``action_rejected``
    on a refused change, and ``languages_degraded`` when no meeting language
    pair is configured (so the operator learns why a direction toggle is a
    no-op cycle instead of it failing silently)."""
    payload = build_state_payload()
    if rejected_reason is not None:
        payload["action_rejected"] = {"reason": rejected_reason}
    if not _meeting_languages():
        payload["languages_degraded"] = True
    return payload


async def apply_interpretation(
    *,
    enabled: bool | None = None,
    room_tts_language: str | None = None,
) -> dict[str, Any]:
    """Apply an interpretation update, mirroring admin_audio's POST path.

    Re-uses the same validation + persistence the GUI route uses, so the daemon
    and GUI cannot disagree on what's valid. On re-enable without a direction,
    the core reads ``interpretation_last_room_tts_language`` and applies that,
    so the daemon never has to know about it. Returns the refreshed state
    payload after applying.
    """
    body: dict[str, Any] = {}
    if enabled is not None:
        body["enabled"] = enabled
    if room_tts_language is not None:
        body["room_tts_language"] = room_tts_language

    rejected_reason = await _run_interpretation_core(body)
    return _payload_with_outcome(rejected_reason)


async def apply_tts_on() -> dict[str, Any]:
    """Turn room/GB10 TTS ON deterministically (the SP325 Phone short-press).

    Sets BOTH flags the audible path needs, atomically and server-side:
    ``tts_enabled`` (the gate ``local_sink.should_enable_local_sink`` checks,
    which the daemon never used to set, so a button press changed direction but
    produced no sound) and ``interpretation_enabled``. Re-enabling without a
    direction restores the last active direction via the core. The core's
    listener reconcile then registers the local-sink listener so the fan-out
    reflects the new state immediately.
    """
    from meeting_scribe.audio.local_sink import SETTINGS_TTS_ENABLED

    _save_settings_override({SETTINGS_TTS_ENABLED: True})
    rejected_reason = await _run_interpretation_core({"enabled": True})
    return _payload_with_outcome(rejected_reason)


async def apply_tts_off() -> dict[str, Any]:
    """Turn room/GB10 TTS OFF deterministically (the SP325 Phone long-press).

    Clears ``tts_enabled`` and disables interpretation through the core, whose
    listener reconcile then purges the local-sink listener (since
    ``should_enable_local_sink`` is now False). That purge also clears the
    "TTS stalled" health badge, which a leaked listener would otherwise keep
    lit after the outputs were turned off.
    """
    from meeting_scribe.audio.local_sink import SETTINGS_TTS_ENABLED

    _save_settings_override({SETTINGS_TTS_ENABLED: False})
    rejected_reason = await _run_interpretation_core({"enabled": False})
    return _payload_with_outcome(rejected_reason)


def _make_synthetic_request(body: dict[str, Any]) -> Any:
    """Build a starlette Request that the admin handler can read JSON from."""
    import json as _json

    from starlette.requests import Request

    raw = _json.dumps(body).encode()

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": raw, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "headers": [(b"content-type", b"application/json")],
        "path": "/api/internal/speakerphone/synthetic",
        "raw_path": b"/api/internal/speakerphone/synthetic",
        "query_string": b"",
        # Mark the request as internal so the cookie-session guard can
        # skip CSRF + admin-password checks. The guard wrapper in
        # routes/admin_speakerphone.py honours this.
        "state": {"speakerphone_internal": True},
    }
    return Request(scope, receive)


# ── Mic mute ────────────────────────────────────────────────────────────


async def apply_mic_mute_toggle() -> dict[str, Any]:
    """Toggle the soft mic mute, mirroring the GUI's POST flow.

    Calls the cookie-auth-free ``apply_mic_mute_core`` directly (authorized by
    UDS transport); the old synthetic-request-through-the-route path re-ran the
    admin guard and returned 403, silently dropping the press.
    """
    from meeting_scribe.routes.admin_audio import apply_mic_mute_core

    current = bool(getattr(state, "mic_input_muted", False))
    apply_mic_mute_core(not current)
    return build_state_payload()


# ── Meeting record toggle (the atomic Teams-from-idle path) ─────────────


async def apply_meeting_record_toggle() -> dict[str, Any]:
    """Start a meeting (with the default profile) or stop the active one.

    Atomicity: settings updates are persisted *before* attempting to
    start the meeting. If start fails, the prior settings snapshot is
    restored so a half-applied profile is never visible to the next
    button press. Stop has no rollback path (it's already idempotent
    end-state for the daemon).
    """
    meeting = getattr(state, "current_meeting", None)
    if meeting is not None:
        # SP325 LED-echo guard. When a meeting starts (from the GUI, the
        # browser, OR this button), the LED loop drives the off-hook/recording
        # LED, and the SP325 firmware answers that hook-state change with a
        # phantom call-button report (~1 s later) that decodes as a Teams
        # short-press. Without this guard that echo immediately toggles the
        # just-started meeting back OFF: the "I start a meeting and it ends
        # with nothing captured" failure (2026-06-17). No human starts then
        # stops within a couple of seconds, so a record-toggle that would stop
        # a meeting which only just began is the hardware echo, not a deliberate
        # press: ignore it. The GUI / browser Stop does not route through here,
        # so an explicit stop is never blocked.
        started = getattr(state, "meeting_start_time", 0.0) or 0.0
        age = (time.monotonic() - started) if started else None
        if age is not None and age < _RECORD_TOGGLE_START_GUARD_S:
            logger.warning(
                "speakerphone: ignoring meeting_record_toggle %.2fs after start "
                "(SP325 call-button LED-echo guard, threshold=%.1fs)",
                age,
                _RECORD_TOGGLE_START_GUARD_S,
            )
            return build_state_payload()
        # Currently recording - stop. No settings touched.
        return await _stop_meeting()

    return await _start_meeting_with_default_profile()


async def _stop_meeting() -> dict[str, Any]:
    # Re-use the same lifecycle lock the GUI route uses.
    from meeting_scribe.routes.meeting_lifecycle import (
        _get_meeting_lifecycle_lock,
        _stop_meeting_locked,
    )

    async with _get_meeting_lifecycle_lock():
        await _stop_meeting_locked()
    return build_state_payload()


async def _start_meeting_with_default_profile() -> dict[str, Any]:
    """Apply the speakerphone default profile, then start a meeting.

    Pre-PR1.D-extended: this function direct-wrote ``interpretation_enabled``,
    ``room_tts_language``, ``interpretation_last_room_tts_language``,
    ``admin_tts_language`` to ``settings.json`` via
    ``_save_settings_override(updates)``, BYPASSING the canonical
    admin_audio interpretation handler's collision validator. Every
    physical button press could overwrite the operator's saved
    interpretation setup with whatever was in the mapping doc.

    Now: interpretation fields go through ``apply_interpretation`` which
    routes through the canonical handler (``audio_interpretation_post``)
    so the validators fire. ``meeting_languages`` has no canonical
    handler - it's a single-writer key - and is direct-written here as
    before.
    """
    from meeting_scribe.routes.meeting_lifecycle import (
        _get_meeting_lifecycle_lock,
        _start_meeting_locked,
    )

    doc = mapping.load()
    profile = doc.get("default_meeting_profile", {})
    languages = profile.get("languages") or []
    settings_before = dict(_load_settings_override())

    # ── Languages (single-writer key, direct write) ─────────────────
    languages_update: dict[str, Any] = {}
    if isinstance(languages, list) and languages:
        languages_update["meeting_languages"] = list(languages)
    if languages_update:
        _save_settings_override(languages_update)

    # ── Interpretation (route through canonical handler) ────────────
    # The canonical ``apply_interpretation`` will emit a
    # ``speakerphone_interpretation_rejected`` admin notification if the
    # validator refuses the change; we let the meeting start anyway -
    # the operator sees the notification and can resolve the underlying
    # collision before the next press.
    profile_enabled = profile.get("interpretation_enabled")
    profile_room_lang = profile.get("room_tts_language")
    profile_admin_lang = profile.get("admin_tts_language")
    if isinstance(profile_enabled, bool) or isinstance(profile_room_lang, str):
        await apply_interpretation(
            enabled=profile_enabled if isinstance(profile_enabled, bool) else None,
            room_tts_language=profile_room_lang if isinstance(profile_room_lang, str) else None,
        )
    if isinstance(profile_admin_lang, str):
        # admin_tts_language isn't part of apply_interpretation's narrow
        # signature; route the body through the canonical core directly so
        # the validator still fires (and without the old route-handler 403).
        from meeting_scribe.routes.admin_audio import apply_interpretation_core
        from meeting_scribe.server_support import admin_notifications

        response = await apply_interpretation_core({"admin_tts_language": profile_admin_lang})
        if getattr(response, "status_code", 200) >= 400:
            body_text = ""
            body_attr = getattr(response, "body", None)
            if isinstance(body_attr, (bytes, bytearray)):
                body_text = body_attr.decode("utf-8", errors="replace")
            logger.warning(
                "speakerphone: profile admin_tts_language=%s rejected (status=%s body=%s)",
                profile_admin_lang,
                response.status_code,
                body_text[:300],
            )
            admin_notifications.put_notification(
                "speakerphone_profile_rejected",
                field="admin_tts_language",
                requested=profile_admin_lang,
                handler_status=response.status_code,
                handler_body=body_text[:300],
            )

    request = _make_synthetic_request({})
    try:
        async with _get_meeting_lifecycle_lock():
            await _start_meeting_locked(request)
    except Exception:
        # Restore prior settings so a failed start doesn't leave a
        # half-applied profile visible to the next press. Best-effort -
        # if rollback itself fails we still want to surface the original
        # exception. Note: this rolls back the ``meeting_languages``
        # direct-write AND any interpretation changes that the canonical
        # handler accepted. Restoring via _save_settings_override
        # bypasses validators on purpose (we're returning to a
        # known-good prior state, not asserting a new one).
        with contextlib.suppress(Exception):
            _save_settings_override(settings_before)
        logger.exception("speakerphone: meeting start failed; rolled back settings")
        raise
    return build_state_payload()


# ── LED test (drives each pattern in sequence so the user can preview) ──


async def play_led_test(write_cb) -> None:
    """Play each LED pattern for ~1 s in sequence.

    ``write_cb`` is a callback taking ``bool`` and writing the Mute LED.
    Used by both the GUI (which records the names of patterns it played
    for display) and the daemon (which actually drives the hardware).
    """
    from meeting_scribe.speakerphone.constants import LED_PATTERNS

    for name in ("solid", "blink", "slow_pulse", "fast_blink", "off"):
        schedule = LED_PATTERNS[name]
        # Play roughly one cycle of the pattern, ~1 s window.
        end_at = time.monotonic() + 1.0
        on = True
        idx = 0
        while time.monotonic() < end_at:
            pair = schedule[idx % len(schedule)]
            for slot in pair:
                if slot <= 0:
                    on = not on
                    continue
                write_cb(on)
                await asyncio.sleep(slot / 1000.0)
                on = not on
            idx += 1
    write_cb(False)
