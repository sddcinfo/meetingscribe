"""Admin Audio routing API - pairs with admin-audio-card.js.

Endpoints:

* ``GET /api/admin/audio/devices`` - live ``pw-dump`` enumeration of
  all audio sinks + sources, plus the currently-persisted routing
  selection (``mic_node`` / ``sink_node`` / ``mic_active``).
* ``POST /api/admin/audio/route`` - accepts any subset of
  ``{mic_node, sink_node, mic_active}``; persists to the settings
  override file, then reconciles live state:

    * ``ServerMicCapture`` is started, retargeted, or stopped to match
      ``(mic_active, mic_node)``.
    * The :class:`LocalSinkListener` is retargeted to the new
      ``sink_node`` without a full re-registration so an operator
      switching from BT to USB doesn't drop any in-flight TTS.
* ``GET/POST /api/admin/audio/interpretation`` - room-speaker
  interpretation enablement, pause tuning, targeted mute controls, and
  per-transport listener counts.
* ``GET/POST /api/admin/audio/glasses`` - glasses A2DP TTS output
  enablement, target sink node, and target language. Independent of
  ``tts/enabled``: the glasses are a separate physical output an
  operator may want on while the admin/room sinks are off.

Cookie-gated by ``_require_admin_response``; CSRF-protected by the
Origin allowlist middleware. Cache-Control: no-store applies via the
existing ``/api/admin/`` middleware.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from meeting_scribe.audio.audio_routing import (
    SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE,
    SETTINGS_AUDIO_GLASSES_TTS_SINK_NODE,
    SETTINGS_AUDIO_MEETING_MIC_ACTIVE,
    SETTINGS_AUDIO_MEETING_MIC_NODE,
    SETTINGS_AUDIO_ROOM_TTS_SINK_NODE,
    enumerate_audio_devices,
    get_routing_settings,
    set_device_volume,
)
from meeting_scribe.runtime import state
from meeting_scribe.server_support.admin_guard import _require_admin_response
from meeting_scribe.server_support.settings_store import (
    _effective_interpretation_enabled,
    _effective_interpretation_idle_drain_ms,
    _effective_interpretation_pause_flush_ms,
    _load_settings_override,
    _save_settings_override,
)

logger = logging.getLogger(__name__)
router = APIRouter()

# Non-route helpers live in admin_audio_helpers.py (size ceiling); re-exported so
# the handlers below + external importers keep using meeting_scribe.routes.admin_audio.
from meeting_scribe.routes.admin_audio_helpers import (  # noqa: F401
    _apply_interpretation_live,
    _apply_interpretation_mute,
    _audio_transport_counts,
    _bad_request,
    _effective_settings_after_updates,
    _glasses_payload,
    _glasses_status_payload,
    _interpretation_payload,
    _reconcile_local_sink_or_log,
    _route_failure,
    _validate_admin_room_collision,
    _validate_room_tts_route,
)


@router.get("/api/admin/audio/devices")
async def audio_devices_endpoint(request: Request) -> JSONResponse:
    """Enumerate audio sinks + sources for the routing UI.

    Returns the live device list plus the persisted selection so the
    UI can render the dropdowns + select the operator's last choice
    in one round-trip.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    devices = await enumerate_audio_devices()
    selection = get_routing_settings(_load_settings_override())
    selection["server_mic_active_live"] = bool(state.server_mic_active)
    return JSONResponse({"devices": devices, "selection": selection})


@router.get("/api/admin/audio/route")
async def audio_route_get(request: Request) -> JSONResponse:
    """Return just the persisted selection (no device enumeration)."""
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    selection = get_routing_settings(_load_settings_override())
    selection["server_mic_active_live"] = bool(state.server_mic_active)
    return JSONResponse(selection)


@router.get("/api/admin/audio/interpretation")
async def audio_interpretation_get(request: Request) -> JSONResponse:
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    if not _reconcile_local_sink_or_log():
        return _route_failure("ensure_local_sink_listener")
    return JSONResponse(_interpretation_payload())


@router.post("/api/admin/audio/interpretation")
async def audio_interpretation_post(request: Request) -> JSONResponse:
    deny = _require_admin_response(request)
    if deny is not None:
        return deny

    try:
        body = await request.json()
    except Exception:
        body = {}
    return await apply_interpretation_core(body)


async def apply_interpretation_core(body: Any) -> JSONResponse:
    """Validate + apply an interpretation update from an already-parsed body.

    This is the cookie-auth-free core of ``audio_interpretation_post``: the
    route handler runs the admin guard then delegates here, and the internal
    speakerphone path (authorized by UDS transport) calls it DIRECTLY. The
    daemon used to build a synthetic Request and call the route handler, which
    re-ran the cookie guard and returned 403, so every physical button press
    silently no-op'd. Calling the core removes that bug while keeping the GUI
    and the daemon on identical validation + persistence.
    """
    if not isinstance(body, dict):
        return _bad_request("JSON object expected")

    updates: dict[str, Any] = {}
    if "enabled" in body:
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            return _bad_request("enabled must be a boolean")
        updates["interpretation_enabled"] = enabled
        # When the caller re-enables interpretation WITHOUT specifying a
        # direction, fall back to the persisted "last active direction"
        # so the second long-press of the speakerphone Phone button
        # restores the user's most recent choice. The speakerphone daemon
        # relies on this contract for the Phone-long-press toggle.
        if enabled and "room_tts_language" not in body:
            from meeting_scribe.server_support.settings_store import (
                _effective_interpretation_last_room_tts_language,
            )

            last = _effective_interpretation_last_room_tts_language()
            updates["room_tts_language"] = last
    if "pause_flush_ms" in body:
        pause_ms = body.get("pause_flush_ms")
        if not isinstance(pause_ms, int) or pause_ms < 100 or pause_ms > 60000:
            return _bad_request("pause_flush_ms must be an integer between 100 and 60000")
        updates["interpretation_pause_flush_ms"] = pause_ms
    if "idle_drain_ms" in body:
        idle_ms = body.get("idle_drain_ms")
        if not isinstance(idle_ms, int) or idle_ms < 100 or idle_ms > 60000:
            return _bad_request("idle_drain_ms must be an integer between 100 and 60000")
        updates["interpretation_idle_drain_ms"] = idle_ms
    if "tts_voice_mode" in body:
        # Studio is the only supported mode - cloned per-speaker voices
        # retired. Reject rather than silently coerce, so a stale client
        # gets a visible error instead of a false "saved" response.
        raw_mode = body.get("tts_voice_mode")
        if raw_mode != "studio":
            return _bad_request("tts_voice_mode must be 'studio' (the only supported mode)")
        updates["tts_voice_mode"] = raw_mode

    for lang_key in ("local_sink_language", "admin_tts_language", "room_tts_language"):
        if lang_key not in body:
            continue
        from meeting_scribe.languages import LANGUAGE_REGISTRY

        raw_lang = body.get(lang_key)
        allowed = {code for code, lang in LANGUAGE_REGISTRY.items() if lang.tts_native}
        if lang_key == "room_tts_language":
            allowed = allowed | {"all"}
        if not isinstance(raw_lang, str) or raw_lang not in allowed:
            return _bad_request(f"{lang_key} must be a TTS-supported language code")
        updates["admin_tts_language" if lang_key == "local_sink_language" else lang_key] = raw_lang
        # Persist room direction changes as the "last active direction"
        # so a subsequent re-enable (with no explicit direction) restores
        # the user's choice. Speakerphone Phone-long-press relies on this.
        # GUI direction changes and daemon direction changes both flow
        # through here, so the persisted value is always in lock-step
        # with the currently-applied state - single writer guarantee.
        if lang_key == "room_tts_language":
            updates["interpretation_last_room_tts_language"] = raw_lang

    mute = body.get("mute")
    if mute is not None and mute not in (
        "mute_room_speaker",
        "mute_web",
        "mute_bt_headsets",
        "unmute_room_speaker",
        "unmute_web",
        "unmute_bt_headsets",
    ):
        return _bad_request("mute must be a known mute/unmute command")

    if not updates and mute is None:
        return _bad_request("no recognized interpretation controls in body")

    if updates:
        # A change to ``room_tts_language`` (or ``admin_tts_language``)
        # can transition the routing into the dual-render echo state
        # (admin sink == room sink, room lang covers admin lang). Run
        # the same collision validator the route POST uses so the bad
        # config never gets persisted via this endpoint either.
        current_settings = _load_settings_override()
        collision_error = _validate_admin_room_collision(
            body=body, current=current_settings, updates=updates
        )
        if collision_error is not None:
            return collision_error
        _save_settings_override(updates)
        enabled = _effective_interpretation_enabled()
        await _apply_interpretation_live(enabled)
        if state.interpretation_buffer is not None:
            state.interpretation_buffer.pause_flush_ms = _effective_interpretation_pause_flush_ms()
            state.interpretation_buffer.idle_drain_ms = _effective_interpretation_idle_drain_ms()

    if mute is not None:
        await _apply_interpretation_mute(mute)

    return JSONResponse(_interpretation_payload())


@router.post("/api/admin/audio/mic")
async def audio_mic_mute_post(request: Request) -> JSONResponse:
    """Toggle the soft input-mute.

    Body: ``{"muted": bool}``. Mutes the captured microphone at the
    input boundary - true privacy pause, no audio reaches the PCM file
    and no transcript is generated for the muted span. The state is
    runtime-only (not persisted, reset on meeting start) so a stale
    operator toggle cannot quietly suppress a future meeting.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return _bad_request("invalid JSON")
    if not isinstance(body, dict) or "muted" not in body:
        return _bad_request("body must include muted (bool)")
    muted = body.get("muted")
    if not isinstance(muted, bool):
        return _bad_request("muted must be a boolean")
    return apply_mic_mute_core(muted)


def apply_mic_mute_core(muted: bool) -> JSONResponse:
    """Apply the soft input-mute. Cookie-auth-free core shared by the route
    handler (after the admin guard) and the internal speakerphone path, so a
    physical mic-mute press no longer routes through the cookie guard (which
    returned 403 and silently dropped the press)."""
    try:
        state.mic_input_muted = bool(muted)
    except Exception:
        return _route_failure("apply_mic_mute")

    logger.info("admin_audio: mic_input_muted=%s", state.mic_input_muted)
    return JSONResponse(_interpretation_payload())


@router.post("/api/admin/audio/tts/enabled")
async def audio_tts_enabled_post(request: Request) -> JSONResponse:
    """Toggle the explicit TTS opt-in (PR1.I).

    Body: ``{"enabled": bool}``. Persists ``tts_enabled`` to the
    settings store and reconciles the local-sink listener so the
    flip takes effect immediately - operator can toggle TTS off
    without clearing their saved sink configuration.

    Pre-PR1.I, ``audio/local_sink.should_enable_local_sink()``
    auto-engaged TTS whenever ANY sink was configured. That made
    setting ``audio_room_tts_sink_node`` for room mic capture
    impossible without also getting unsolicited TTS playback. Now
    sink configuration and TTS engagement are independent: the sink
    is the routing destination, ``tts_enabled`` is operator intent.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return _bad_request("invalid JSON")
    if not isinstance(body, dict) or "enabled" not in body:
        return _bad_request("body must include enabled (bool)")
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return _bad_request("enabled must be a boolean")

    from meeting_scribe.audio.local_sink import (
        SETTINGS_TTS_ENABLED,
        ensure_local_sink_listener_registered,
    )

    _save_settings_override({SETTINGS_TTS_ENABLED: enabled})
    # Reconcile so a flip-off immediately tears down the listener and
    # a flip-on (with a sink already configured) immediately registers
    # one. Failures are logged but not surfaced - the persisted flag
    # is the source of truth and the next reconcile cycle will catch up.
    try:
        ensure_local_sink_listener_registered()
    except Exception:
        logger.exception("audio_tts_enabled_post: local-sink reconcile failed")

    logger.info("admin_audio: tts_enabled=%s", enabled)
    return JSONResponse({"applied": True, "tts_enabled": enabled})


@router.get("/api/admin/audio/tts/enabled")
async def audio_tts_enabled_get(request: Request) -> JSONResponse:
    """Read the current ``tts_enabled`` flag (PR1.I)."""
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    from meeting_scribe.audio.local_sink import SETTINGS_TTS_ENABLED

    settings = _load_settings_override()
    return JSONResponse({"tts_enabled": bool(settings.get(SETTINGS_TTS_ENABLED, False))})


@router.get("/api/admin/audio/glasses")
async def audio_glasses_get(request: Request) -> JSONResponse:
    """Read the current glasses TTS enablement/sink/language + live listener state."""
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    return JSONResponse(_glasses_payload())


@router.post("/api/admin/audio/glasses")
async def audio_glasses_post(request: Request) -> JSONResponse:
    """Update glasses TTS enablement/sink/language. See ``apply_glasses_core``."""
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        body = {}
    return await apply_glasses_core(body)


@router.post("/api/admin/audio/glasses/display-mode")
async def audio_glasses_display_mode_post(request: Request) -> JSONResponse:
    """Set the lens display mode: ``{"mode": "both"|"en"|"ja"}`` -> ``{"mode": ...}``.

    A display-only filter over which language column the GO3 lens renders;
    translation still runs both directions and English glasses TTS is
    unaffected. Delegates to the canonical ``set_lens_display_mode`` core
    (persist + broadcast). Deliberately does NOT reconcile audio routing or
    restart the display unit, so an unrelated audio-routing error can never
    fail a display-only change.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return _bad_request("invalid JSON")
    if not isinstance(body, dict) or "mode" not in body:
        return _bad_request("body must include mode (both|en|ja)")
    mode = body.get("mode")
    if not isinstance(mode, str):
        return _bad_request("mode must be a string")

    from meeting_scribe.glasses_display import set_lens_display_mode

    try:
        applied = await set_lens_display_mode(mode)
    except ValueError as exc:
        return _bad_request(str(exc))
    return JSONResponse({"mode": applied})


@router.post("/api/admin/audio/glasses/display-mode/cycle")
async def audio_glasses_display_mode_cycle_post(request: Request) -> JSONResponse:
    """Advance the lens display mode to the next value: both -> en -> ja -> both.

    No request body. Atomic server-side read-compute-write, for a glasses
    button dispatcher that cannot safely read the current mode and write the
    next one across two separate requests. Delegates to
    ``glasses_display.cycle_lens_display_mode``, which skips any single
    language invalid for the active meeting pair and always lands on a
    value within one lap. Returns the mode actually applied.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny

    from meeting_scribe.glasses_display import cycle_lens_display_mode

    applied = await cycle_lens_display_mode()
    return JSONResponse({"mode": applied})


@router.get("/api/admin/audio/glasses/status")
async def audio_glasses_status_get(request: Request) -> JSONResponse:
    """Real glasses connection signals: BT link, A2DP sink presence, lens
    service state.

    Distinct from ``GET /api/admin/audio/glasses``'s ``listener_active``,
    which only reflects settings permitting registration, not whether the
    device is actually paired, connected, or the lens sidecar is running.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    return JSONResponse(await _glasses_status_payload())


async def apply_glasses_core(body: Any) -> JSONResponse:
    """Validate + apply a glasses TTS update from an already-parsed body.

    Persists only the keys the caller supplied (partial patch, like
    ``apply_interpretation_core``), then reconciles the local-sink listener
    set so the glasses A2DP listener registers or unregisters immediately -
    an operator turning glasses TTS off shouldn't have to wait for the next
    unrelated routing change to pick it up.
    """
    if not isinstance(body, dict):
        return _bad_request("JSON object expected")

    from meeting_scribe.audio.local_sink import (
        SETTINGS_GLASSES_TTS_ENABLED,
        SETTINGS_GLASSES_TTS_LANGUAGE,
    )
    from meeting_scribe.glasses_display import SETTINGS_GLASSES_DISPLAY_ENABLED

    updates: dict[str, Any] = {}
    if "enabled" in body:
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            return _bad_request("enabled must be a boolean")
        updates[SETTINGS_GLASSES_TTS_ENABLED] = enabled
    if "display_enabled" in body:
        display_enabled = body.get("display_enabled")
        if not isinstance(display_enabled, bool):
            return _bad_request("display_enabled must be a boolean")
        updates[SETTINGS_GLASSES_DISPLAY_ENABLED] = display_enabled
    if "sink_node" in body:
        sink_node = body.get("sink_node")
        if not isinstance(sink_node, str):
            return _bad_request("sink_node must be a string")
        updates[SETTINGS_AUDIO_GLASSES_TTS_SINK_NODE] = sink_node.strip()
    if "language" in body:
        from meeting_scribe.languages import LANGUAGE_REGISTRY

        language = body.get("language")
        allowed = {code for code, lang in LANGUAGE_REGISTRY.items() if lang.tts_native}
        if not isinstance(language, str) or language not in allowed:
            return _bad_request("language must be a TTS-supported language code")
        updates[SETTINGS_GLASSES_TTS_LANGUAGE] = language

    if not updates:
        return _bad_request("no recognized glasses controls in body")

    _save_settings_override(updates)

    from meeting_scribe.audio.audio_routing import reconcile_audio_routing

    try:
        await reconcile_audio_routing()
    except Exception:
        return _route_failure("reconcile_audio_routing")

    # Best-effort, never raises - a display-unit hiccup must not turn a
    # successful TTS-sink update into a 500. Runs on every patch (not just
    # display_enabled changes) since a sink_node edit also changes what
    # _resolve_glasses_mac sees, so the display toggle should take effect
    # immediately either way.
    from meeting_scribe.glasses_display import ensure_glasses_display_registered

    await ensure_glasses_display_registered()

    return JSONResponse(_glasses_payload())


@router.post("/api/admin/audio/route")
async def audio_route_post(request: Request) -> JSONResponse:
    """Update the routing selection.

    Body accepts any subset of
    ``{mic_node, admin_sink_node, room_sink_node, mic_active}``
    so the UI can patch one field at a time. Unspecified fields are
    left untouched. Strings are normalized: empty string clears.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    body: Any
    try:
        body = await request.json()
    except Exception:
        return _bad_request("invalid JSON")
    if not isinstance(body, dict):
        return _bad_request("body must be an object")

    updates: dict[str, Any] = {}
    if "mic_node" in body:
        v = body.get("mic_node")
        if v is not None and not isinstance(v, str):
            return _bad_request("mic_node must be string or null")
        updates[SETTINGS_AUDIO_MEETING_MIC_NODE] = (v or "").strip()
    if "admin_sink_node" in body:
        v = body.get("admin_sink_node")
        if v is not None and not isinstance(v, str):
            return _bad_request("admin_sink_node must be string or null")
        updates[SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE] = (v or "").strip()
    if "room_sink_node" in body:
        v = body.get("room_sink_node")
        if v is not None and not isinstance(v, str):
            return _bad_request("room_sink_node must be string or null")
        updates[SETTINGS_AUDIO_ROOM_TTS_SINK_NODE] = (v or "").strip()
    if "mic_active" in body:
        v = body.get("mic_active")
        if not isinstance(v, bool):
            return _bad_request("mic_active must be boolean")
        updates[SETTINGS_AUDIO_MEETING_MIC_ACTIVE] = v

    if not updates:
        return _bad_request("no fields provided")

    current_settings = _load_settings_override()
    route_error = _validate_room_tts_route(body=body, current=current_settings, updates=updates)
    if route_error is not None:
        return route_error
    collision_error = _validate_admin_room_collision(
        body=body, current=current_settings, updates=updates
    )
    if collision_error is not None:
        return collision_error

    # Derive (stable_id, discriminator) for the new mic_node when the
    # operator supplied one. Phase-1 auto-rebind needs this pair so a
    # subsequent USB reconnect can be resolved without operator help.
    # Done BEFORE the save so they land in the same settings transaction.
    if "mic_node" in body and updates.get(SETTINGS_AUDIO_MEETING_MIC_NODE):
        from meeting_scribe.audio.audio_routing import (
            SETTINGS_AUDIO_MEETING_MIC_DISCRIMINATOR,
            SETTINGS_AUDIO_MEETING_MIC_STABLE_ID,
            derive_stable_identity_for_node,
        )

        new_node = updates[SETTINGS_AUDIO_MEETING_MIC_NODE]
        stable_id, discriminator = await derive_stable_identity_for_node(new_node)
        updates[SETTINGS_AUDIO_MEETING_MIC_STABLE_ID] = stable_id
        updates[SETTINGS_AUDIO_MEETING_MIC_DISCRIMINATOR] = discriminator
        if not stable_id:
            logger.warning(
                "audio_route_post: no stable_id extractable for mic_node=%s - "
                "auto-rebind disabled until device re-saved while connected",
                new_node,
            )
    elif "mic_node" in body and updates.get(SETTINGS_AUDIO_MEETING_MIC_NODE) == "":
        # Mic explicitly cleared - drop the identity too so a future
        # bind starts from a clean slate.
        from meeting_scribe.audio.audio_routing import (
            SETTINGS_AUDIO_MEETING_MIC_DISCRIMINATOR,
            SETTINGS_AUDIO_MEETING_MIC_STABLE_ID,
        )

        updates[SETTINGS_AUDIO_MEETING_MIC_STABLE_ID] = ""
        updates[SETTINGS_AUDIO_MEETING_MIC_DISCRIMINATOR] = None

    _save_settings_override(updates)
    settings = _load_settings_override()
    selection = get_routing_settings(settings)

    # Apply mic + sink side via the shared self-heal helper. This wires
    # in the stable-id auto-rebind, surfaces failure-path notifications,
    # and returns a ReconcileOutcome the SPA can render directly.
    from meeting_scribe.audio.audio_routing import reconcile_audio_routing

    try:
        outcome = await reconcile_audio_routing()
    except Exception:
        return _route_failure("reconcile_audio_routing")

    selection["server_mic_active_live"] = bool(state.server_mic_active)
    selection["reconcile_outcome"] = outcome
    return JSONResponse(selection)


# ── Transactional verbatim-restore endpoint (PR1.E) ─────────────────


@router.post("/api/admin/audio/route/restore")
async def audio_route_restore_post(request: Request) -> JSONResponse:
    """Atomically restore a previously-snapshotted audio route.

    Two-phase commit, never persists on failure:

      * **Phase 1 - dry run.** Calls
        ``audio_routing.evaluate_route_dry_run(candidate)`` to compute
        what the effective route WOULD be after a reconcile. Byte-
        compares effective to candidate. On drift → 422 with
        ``restore_drift`` and ZERO disk/state mutation. On match →
        proceed.
      * **Phase 2 - commit.** Persists the candidate via
        ``_save_settings_override``, clears
        ``state.audio_route_runtime_override`` (the runtime mute set
        by background reconciles), then runs the live
        ``reconcile_audio_routing`` to bring the audio subsystem to
        the validated state. Returns 200 + effective route.

    Defense-in-depth: after Phase 2, re-runs the dry-run and asserts
    effective still equals candidate. If a TOCTOU race made them
    diverge (e.g. USB device unplugged in the millisecond window),
    rolls back the in-memory pre-call state, snapshots the live one
    for forensics, and returns 500 ``restore_race``.

    Bypasses ``_validate_room_sink_pairing`` and
    ``_validate_admin_room_collision`` by design - snapshots are by
    definition routes that were live; restoring them is operator-
    authorized rollback, not a new configuration request.

    Body shapes:

      * ``{"snapshot_id": "<ulid>"}`` - restore a specific snapshot.
      * ``{"route": {...}, "expected_route": {...}}`` - direct restore
        without going through the snapshot store. ``expected_route``
        is the byte-compare target (must equal the post-reconcile
        effective state for the call to succeed).
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return _bad_request("invalid JSON")
    if not isinstance(body, dict):
        return _bad_request("body must be an object")

    from meeting_scribe.audio.audio_routing import (
        evaluate_route_dry_run,
        get_routing_settings,
        reconcile_audio_routing,
    )
    from meeting_scribe.runtime import state as _state
    from meeting_scribe.server_support.settings_store import (
        ROUTE_BUNDLE_KEYS,
        get_route_snapshot,
        snapshot_route_bundle,
    )

    # Resolve candidate from either body shape.
    snapshot_id = body.get("snapshot_id")
    if isinstance(snapshot_id, str) and snapshot_id:
        bundle = get_route_snapshot(snapshot_id)
        if bundle is None:
            return JSONResponse(
                {
                    "applied": False,
                    "errors": [
                        {
                            "code": "snapshot_not_found",
                            "snapshot_id": snapshot_id,
                            "hint": "list available snapshots via GET /api/admin/audio/route/snapshots",
                        }
                    ],
                },
                status_code=404,
            )
        candidate_route = bundle.get("route") or {}
    else:
        explicit_route = body.get("route")
        expected_route = body.get("expected_route")
        if not isinstance(explicit_route, dict) or not isinstance(expected_route, dict):
            return _bad_request(
                "body must include either snapshot_id (string) "
                "or both route + expected_route (objects)"
            )
        if explicit_route != expected_route:
            return _bad_request(
                "route and expected_route must be byte-equal - restore is exact-apply, not merge"
            )
        candidate_route = dict(explicit_route)

    if not isinstance(candidate_route, dict):
        return _bad_request("snapshot route is not a dict")

    # Filter to ROUTE_BUNDLE_KEYS so unrelated metadata (snapshot id,
    # reason, timestamps) doesn't leak into the dry-run input.
    candidate = {key: candidate_route.get(key) for key in ROUTE_BUNDLE_KEYS}

    # ── Phase 1: dry-run evaluation ──────────────────────────────────
    pre_settings = dict(_load_settings_override())
    pre_override = (
        dict(_state.audio_route_runtime_override)
        if isinstance(_state.audio_route_runtime_override, dict)
        else _state.audio_route_runtime_override
    )

    try:
        dry_effective = await evaluate_route_dry_run(candidate)
    except Exception:
        logger.exception("audio_route_restore_post: dry-run evaluation raised")
        return _route_failure("evaluate_route_dry_run")

    if dry_effective != candidate:
        live_effective = get_routing_settings(pre_settings)
        return JSONResponse(
            {
                "applied": False,
                "effective_route": live_effective,
                "errors": [
                    {
                        "code": "restore_drift",
                        "expected": candidate,
                        "would_be": dry_effective,
                        "diff": {
                            key: {
                                "expected": candidate.get(key),
                                "would_be": dry_effective.get(key),
                            }
                            for key in ROUTE_BUNDLE_KEYS
                            if candidate.get(key) != dry_effective.get(key)
                        },
                        "hint": (
                            "the snapshot's route can't be applied verbatim "
                            "against the current device state - collision or "
                            "device drift. resolve and retry."
                        ),
                    }
                ],
            },
            status_code=422,
        )

    # ── Phase 2: commit ──────────────────────────────────────────────
    pre_commit_snapshot_id = snapshot_route_bundle(reason="restore_pre_commit")
    _save_settings_override(candidate)
    _state.audio_route_runtime_override = None
    try:
        await reconcile_audio_routing()
    except Exception:
        logger.exception("audio_route_restore_post: reconcile raised post-commit")
        # Best-effort rollback (the in-memory pre-call state is what
        # we promise to restore).
        _save_settings_override(pre_settings)
        _state.audio_route_runtime_override = pre_override
        return _route_failure("reconcile_audio_routing_post_commit")

    # ── Defense-in-depth: post-commit re-check ───────────────────────
    try:
        post_effective = await evaluate_route_dry_run(candidate)
    except Exception:
        logger.exception("audio_route_restore_post: post-commit dry-run raised")
        post_effective = None

    if post_effective != candidate:
        # TOCTOU race - the device state changed in the millisecond
        # between Phase 1 and Phase 2's reconcile. Snapshot the live
        # state for forensics, then roll back the persisted state and
        # the runtime override to the pre-call snapshot so the system
        # is byte-identical to its pre-call state.
        race_snapshot_id = snapshot_route_bundle(reason="restore_post_commit_rollback")
        _save_settings_override(pre_settings)
        _state.audio_route_runtime_override = pre_override
        return JSONResponse(
            {
                "applied": False,
                "errors": [
                    {
                        "code": "restore_race",
                        "expected": candidate,
                        "post_commit_effective": post_effective,
                        "race_snapshot_id": race_snapshot_id,
                        "rolled_back_to_snapshot_id": pre_commit_snapshot_id,
                        "hint": (
                            "Phase-1 dry-run accepted the candidate but Phase-2 "
                            "reconcile produced a different effective state. "
                            "Persisted state has been rolled back to the pre-call "
                            "values; review device state and retry."
                        ),
                    }
                ],
            },
            status_code=500,
        )

    return JSONResponse(
        {
            "applied": True,
            "effective_route": candidate,
            "snapshot_id": pre_commit_snapshot_id,
        }
    )


@router.get("/api/admin/audio/route/snapshots")
async def audio_route_snapshots_get(request: Request) -> JSONResponse:
    """List the persisted route-bundle snapshots, newest first.

    Each entry contains ``id``, ``reason``, ``route`` (the full tuple
    that can be passed back to ``POST /api/admin/audio/route/restore``).
    Capped at the 20 most-recent bundles via the
    ``ROUTE_SNAPSHOT_RETENTION`` policy.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    from meeting_scribe.server_support.settings_store import list_route_snapshots

    return JSONResponse({"snapshots": list_route_snapshots()})


@router.get("/api/admin/audio/route/runtime-override")
async def audio_route_runtime_override_get(request: Request) -> JSONResponse:
    """Return the current ``state.audio_route_runtime_override`` (if any).

    The override is set by :func:`audio_routing.reconcile_audio_routing`
    when a colliding route is detected at boot - it suppresses the
    offending output at runtime without mutating the persisted route.
    Operator clears it via either a successful ``POST /api/admin/audio/route``
    or ``POST /api/admin/audio/route/restore``.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    from meeting_scribe.runtime import state as _state

    override = _state.audio_route_runtime_override
    return JSONResponse({"runtime_override": override})


# Volume / mute is a different beast from routing - it's per-PipeWire-node
# state owned by WirePlumber, not a meeting-scribe setting. We don't
# persist it: the operator's intent is "make the speakerphone louder right
# now", and the value survives reboots because WirePlumber writes its
# own state file. Persisting in settings.json too would just create a
# stale shadow.
_VOLUME_MAX = 1.5  # matches wpctl's default ceiling (150% / +3.5 dB)


@router.post("/api/admin/audio/volume")
async def audio_volume_post(request: Request) -> JSONResponse:
    """Adjust per-device volume + mute.

    Body: ``{"node_name": str, "volume"?: float in [0, 1.5], "muted"?: bool}``.
    The operator's UI knows the persisted ``node.name`` strings (stable
    across PipeWire restarts), so we resolve them here against the
    live pw-dump enumeration and call wpctl with the numeric node id.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return _bad_request("invalid JSON")
    if not isinstance(body, dict):
        return _bad_request("body must be an object")

    node_name = body.get("node_name")
    if not isinstance(node_name, str) or not node_name.strip():
        return _bad_request("node_name (string) required")
    node_name = node_name.strip()

    volume = body.get("volume")
    if volume is not None:
        if isinstance(volume, bool) or not isinstance(volume, (int, float)):
            return _bad_request("volume must be a number")
        volume = float(volume)
        if volume < 0.0 or volume > _VOLUME_MAX:
            return _bad_request(f"volume must be between 0 and {_VOLUME_MAX}")

    muted = body.get("muted")
    if muted is not None and not isinstance(muted, bool):
        return _bad_request("muted must be boolean")

    if volume is None and muted is None:
        return _bad_request("provide volume and/or muted")

    devices = await enumerate_audio_devices()
    match = next(
        (
            d
            for d in (devices.get("sources", []) + devices.get("sinks", []))
            if d.get("node_name") == node_name
        ),
        None,
    )
    if match is None or match.get("node_id") is None:
        return _bad_request(f"unknown node_name: {node_name}", code=404)

    try:
        ok = await set_device_volume(match["node_id"], volume=volume, muted=muted)
    except Exception:
        return _route_failure("apply_device_volume")
    if not ok:
        return _route_failure("apply_device_volume")

    refreshed = await enumerate_audio_devices()
    refreshed_match = next(
        (
            d
            for d in (refreshed.get("sources", []) + refreshed.get("sinks", []))
            if d.get("node_name") == node_name
        ),
        match,
    )
    return JSONResponse(
        {
            "node_name": node_name,
            "volume": refreshed_match.get("volume"),
            "muted": refreshed_match.get("muted"),
        }
    )


# ── Admin notifications ────────────────────────────────────────
#
# Notifications surfaced via the ``.meeting-banner`` SPA component.
# Producers (mostly ``audio_routing.reconcile_audio_routing``) write rows
# into ``state.pending_admin_notifications`` via
# ``server_support.admin_notifications.put_notification`` and the active
# rows are pulled into ``/api/status``. The dismiss endpoint below flips
# the operator-clicked row's ``dismissed_at`` so subsequent polls hide it
# (the row stays in storage so reloading the SPA doesn't resurrect it).


_KNOWN_NOTIFICATION_KINDS: set[str] = {
    "mic_rebound",
    "mic_ambiguous",
    "mic_unresolved",
    "mic_capture_failed",
    "bt_sink_suggestion",
}


@router.post("/api/admin/notifications/{kind}/dismiss")
async def admin_notification_dismiss(kind: str, request: Request) -> JSONResponse:
    """Mark an admin notification dismissed.

    The kind is the same key the producer used (``mic_rebound`` etc.).
    Unknown kinds return 404 to keep the surface tight - a typo in the
    SPA shouldn't be able to write arbitrary keys.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    if kind not in _KNOWN_NOTIFICATION_KINDS:
        return _bad_request(f"unknown notification kind: {kind}", code=404)

    from meeting_scribe.server_support import admin_notifications

    dismissed = admin_notifications.dismiss_if_present(kind)
    return JSONResponse({"kind": kind, "dismissed": dismissed})
