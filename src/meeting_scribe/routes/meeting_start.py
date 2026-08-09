"""Meeting *start* path helpers, extracted from routes/meeting_lifecycle.py.

Holds ``_meeting_start_preflight`` + ``_start_meeting_locked`` (and the
``_is_background_finalize_enabled`` flag) - the bodies behind the
``POST /api/meeting/start`` handler, which stays in meeting_lifecycle.py
and calls ``_start_meeting_locked`` (re-exported there). Pure move: these
functions call only their own siblings + lazy imports, so no delegation
is needed. Tests patch ``meeting_scribe.audio.mic_liveness.probe_mic_liveness``
at its source, which the lazy import here picks up.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import suppress
from typing import Any

import fastapi
from fastapi.responses import JSONResponse

import meeting_scribe.routes.meeting_lifecycle as _ml
from meeting_scribe.endpoints import resolve_diarize_url
from meeting_scribe.models import MeetingMeta, MeetingState
from meeting_scribe.runtime import state
from meeting_scribe.server_support.active_meeting import (
    _persist_active_meeting,
)
from meeting_scribe.server_support.sessions import (
    _get_draft_layout,
    _get_session_id,
    _set_draft_layout,
)
from meeting_scribe.server_support.voice_seed import _seed_tts_from_enrollments_async

logger = logging.getLogger("meeting_scribe.routes.meeting_lifecycle")


def _is_background_finalize_enabled() -> bool:
    """Phase A returns 200 fast and runs Phase B in a background task
    by default (since 2026-05-08 once the GpuLease primitive +
    recovery driver landed).

    Stop's response time becomes bounded by ASR flush + translation
    drain (~25-30 s) instead of the legacy ~446 s, and a new meeting
    can be started immediately while Phase B's diarize + summary
    continue in the background under the GPU lease.

    Operators can fall back with ``SCRIBE_BACKGROUND_FINALIZE=0`` if
    they hit a regression - the legacy synchronous path is still
    intact and tested by the same test suite.
    """
    return os.environ.get("SCRIBE_BACKGROUND_FINALIZE", "1") != "0"


# Total wait-with-deadline budget for the meeting-start preflight. Must outlast
# a full ASR engine restart (the vLLM Qwen3-ASR scatter crash reschedules the pod
# for ~60-90 s), so a meeting started mid-restart waits it out instead of failing
# with "backends did not warm up". Override via SCRIBE_PREFLIGHT_BUDGET_S.
_DEFAULT_PREFLIGHT_BUDGET_S = 120.0


async def _meeting_start_preflight() -> JSONResponse | None:
    """Synthetic-inference preflight gate (W4). Runs the same probe
    contract that the W6b recovery supervisor uses, against ASR +
    translate + diarize. Wait-with-deadline admission: re-runs the
    probes on a 2 s cadence up to a total budget (default 120 s,
    override via SCRIBE_PREFLIGHT_BUDGET_S) so a normal cold-start
    warmup - OR a backend that is mid-restart - completes before the
    meeting fails.

    The 120 s default (raised from 30 s) exists because the vLLM
    Qwen3-ASR engine can die on rare real-meeting audio (a vendored
    `_merge_multimodal_embeddings` scatter crash, vLLM issue #39408,
    not reproducible with synthetic input) and k8s then reschedules the
    pod; that outage is ~60-90 s, longer than the old 30 s budget, so a
    meeting started during an ASR restart used to fail with "backends
    did not warm up within 30s" even though ASR was simply reloading.
    Retrying is safe: the probe payload is the 1500 ms tone fixture,
    which is proven NOT to trigger the crash, so the warmup loop cannot
    amplify it.

    Returns ``None`` on success; returns a 503 ``JSONResponse`` on
    REQUIRED-backend failure after the budget is exhausted. Diarize
    is WARNING-ONLY (logged, never blocks).

    Failure response shape MATCHES the existing deep_backend_health
    gate so the frontend's "Backends not ready" modal renders the
    same way (``data.not_ready[].backend / .detail``).

    Probe contract: HTTP 200 + valid response schema. NOT non-empty
    transcribed text - the fixture is a 200 Hz tone, not speech, so
    a healthy backend may legitimately return empty content."""
    from meeting_scribe.backends.model_detect import resolve_served_model
    from meeting_scribe.runtime.synthetic_probe import (
        ProbeResult,
        asr_synthetic_probe,
        diarize_health_probe,
        translate_synthetic_probe,
    )

    cfg = state.config
    asr_url = cfg.asr_vllm_url
    asr_model = cfg.asr_model
    translate_url = cfg.translate_vllm_url
    # The served translate model varies with the deployed checkpoint (an FP8
    # to NVFP4 promotion renamed it), so we never pin a literal here. Start
    # from the configured override (may be empty) and detect the live id from
    # the backend inside the retry loop below, once it is up.
    translate_model = cfg.translate_vllm_model or ""
    diarize_url = resolve_diarize_url() or cfg.diarize_url

    # Bring up the shared translate backend by DEFAULT. If autosre-vllm-local was
    # idle-scaled to 0, the probe below would just spin until the budget expires;
    # this non-blocking kick scales it up + builds the in-process backend/queue in
    # the background so a retry (or a later attempt in this budget loop) succeeds.
    # No-op when already ready; a dev sidecar never mutates the shared deployment.
    from meeting_scribe.languages import parse_languages
    from meeting_scribe.runtime.translate_ready import ensure_translate_bringup_started

    ensure_translate_bringup_started(parse_languages(cfg.default_language_pair))

    # TTS is loaded on demand. If this meeting wants spoken output (interpretation /
    # audio-out / local sink), kick its bring-up now (non-blocking scale-up + init)
    # so the first synth does not pay the cold scale + CUDA-graph capture. No-op when
    # TTS is not desired or already ready; a dev sidecar never mutates it.
    from meeting_scribe.runtime.tts_ready import ensure_tts_bringup_started

    ensure_tts_bringup_started()

    budget_s = float(os.environ.get("SCRIBE_PREFLIGHT_BUDGET_S", str(_DEFAULT_PREFLIGHT_BUDGET_S)))
    retry_interval_s = float(os.environ.get("SCRIBE_PREFLIGHT_RETRY_INTERVAL_S", "2"))

    deadline = time.monotonic() + budget_s
    attempt = 0
    last_asr = None
    last_translate = None
    last_mic = None

    # Phase 5 - mic-readiness probe runs in parallel with the inference
    # probes. The probe-local epoch contract (``audio.mic_liveness``)
    # plugs two holes: stale pre-session values
    # can't satisfy the probe, and ``server_mic_active=True`` alone is
    # never accepted as proof.
    from meeting_scribe.audio.mic_liveness import probe_mic_liveness

    while True:
        attempt += 1
        # The served translate model can only be read once the backend answers
        # /v1/models, and its id varies with the deployed checkpoint (FP8 vs
        # NVFP4), so we detect it lazily here instead of pinning a literal.
        # Until it resolves (backend still warming), send NO probe with an empty
        # model - construct a failing ProbeResult so the budget loop waits it out.
        if not translate_model:
            translate_model = await resolve_served_model(translate_url) or ""

        if not translate_model:
            translate_result = ProbeResult(
                status="http_error",
                latency_ms=0.0,
                detail="translate model not yet detected (backend still warming)",
            )
            asr_result, mic_result = await asyncio.gather(
                asr_synthetic_probe(asr_url, asr_model, state.metrics.asr_request_rtt_ms),
                probe_mic_liveness(),
            )
        else:
            # Run every probe concurrently - they hit independent backends
            # and the in-process state, so latency is bounded by the
            # slowest, not the sum.
            asr_result, translate_result, mic_result = await asyncio.gather(
                asr_synthetic_probe(asr_url, asr_model, state.metrics.asr_request_rtt_ms),
                translate_synthetic_probe(
                    translate_url, translate_model, state.metrics.translate_request_rtt_ms
                ),
                probe_mic_liveness(),
            )
        # Diarization is optional + warning-only AND finalize-only (it runs after
        # a meeting stops, not during it). So at start we only do a cheap
        # reachability check (GET /health) - never a diarize INFERENCE, which
        # would be wasted GPU at start and can trip a CUDA illegal-address fault
        # in pyannote on GB10. When disabled, skip entirely so we don't dial an
        # unused URL or log a spurious diarize_degraded warning every meeting.
        diarize_result = (
            await diarize_health_probe(diarize_url)
            if cfg.diarize_enabled
            else ProbeResult(status="ok", latency_ms=0.0, detail="diarization disabled")
        )
        last_asr, last_translate, last_mic = asr_result, translate_result, mic_result

        if asr_result.ok and translate_result.ok and mic_result.ok:
            # Required backends + mic green - succeed even if diarize is
            # still warming. Diarize is enrichment, not a blocker.
            logger.info(
                "Meeting-start preflight passed on attempt %d "
                "(asr=%.0fms translate=%.0fms diarize=%s/%s/%.0fms mic=ok)",
                attempt,
                asr_result.latency_ms,
                translate_result.latency_ms,
                diarize_result.status,
                ("ok" if diarize_result.ok else "warn"),
                diarize_result.latency_ms,
            )
            if not diarize_result.ok:
                logger.warning(
                    "Meeting starting with diarize_degraded "
                    "(status=%s latency=%.0fms detail=%s) - speaker "
                    "labels may be delayed until the backend recovers.",
                    diarize_result.status,
                    diarize_result.latency_ms,
                    diarize_result.detail,
                )
            return None

        # Budget check - out of time, return the latest failure shape.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break

        # Sleep before retrying, but don't oversleep the budget.
        await asyncio.sleep(min(retry_interval_s, max(0.0, remaining)))

    # Budget exhausted. Return the LAST attempt's failures using the
    # ``not_ready`` shape that the frontend modal already understands.
    not_ready: list[dict] = []
    if last_asr is not None and not last_asr.ok:
        not_ready.append(
            {
                "backend": "asr",
                "detail": (
                    f"probe {last_asr.status} ({last_asr.latency_ms:.0f}ms): "
                    f"{last_asr.detail or 'unknown'}"
                ),
            }
        )
    if last_translate is not None and not last_translate.ok:
        not_ready.append(
            {
                "backend": "translate",
                "detail": (
                    f"probe {last_translate.status} ({last_translate.latency_ms:.0f}ms): "
                    f"{last_translate.detail or 'unknown'}"
                ),
            }
        )
    if last_mic is not None and not last_mic.ok:
        not_ready.append(
            {
                "backend": "mic",
                "detail": last_mic.detail,
                "reason": last_mic.reason,
            }
        )
    logger.warning(
        "Refusing to start meeting after %d preflight attempts (budget %.0fs): %s",
        attempt,
        budget_s,
        not_ready,
    )
    return JSONResponse(
        {
            "error": "Backends not ready",
            "not_ready": not_ready,
            "message": (
                f"Backends did not warm up within {budget_s:.0f}s. "
                "Wait for all backend pills in the header to turn green, "
                "then try again."
            ),
        },
        status_code=503,
    )


async def _start_meeting_locked(request: fastapi.Request) -> JSONResponse:
    from meeting_scribe.runtime.meeting_loops import (
        _eager_summary_loop,
        _speaker_catchup_loop,
        _speaker_pulse_loop,
    )
    from meeting_scribe.server_support.backend_health import _deep_backend_health

    # Idempotent fast path: if we're already recording, the caller's
    # intent was "make sure a meeting is running". Return the existing
    # one so duplicate clicks are harmless.
    if state.current_meeting and state.current_meeting.state == MeetingState.RECORDING:
        logger.info(
            "start_meeting called while already recording - returning existing %s",
            state.current_meeting.meeting_id,
        )
        return JSONResponse(
            {
                "meeting_id": state.current_meeting.meeting_id,
                "state": "recording",
                "resumed": True,
                "language_pair": state.current_meeting.language_pair,
            }
        )

    # Parse the request body ONCE so the audio_config branch and the
    # downstream language_pair branch can both see it. FastAPI's
    # ``Request.json()`` cannot be called twice (the body stream is
    # consumed on the first read), and the body is small enough that
    # double parsing isn't worth the contortion.
    try:
        body = await request.json()
    except Exception:
        body = None
    if body is not None and not isinstance(body, dict):
        body = None

    # ── AUDIO CONFIG: read-only check, never persist ──────────────
    # Historical (pre-PR1.D-extended): if the SPA sent ``audio_config``
    # in the start body, this handler called ``_save_settings_override``
    # directly, BYPASSING the canonical admin route's validators
    # (``_validate_room_sink_pairing``, ``_validate_admin_room_collision``).
    # That meant a stale SPA modal with blank sinks could silently
    # corrupt the operator's saved routing on every Start click - the
    # exact "settings at the start of the meeting aren't being respected"
    # outage Brad hit on 2026-05-15.
    #
    # New rule: meeting-start NEVER writes to ``settings.json``. If the
    # caller sent an ``audio_config`` that differs from the persisted
    # state, we 409 with a structured drift error so the SPA knows to
    # PATCH the admin route first (where the real validators run). If
    # the payload matches persisted (idempotent retry), or no
    # audio_config is sent, we proceed against persisted state
    # unchanged.
    has_explicit_audio_config = isinstance(body, dict) and isinstance(
        body.get("audio_config"), dict
    )
    if has_explicit_audio_config:
        from meeting_scribe.audio.audio_routing import validate_routing_payload
        from meeting_scribe.server_support.settings_store import _load_settings_override

        audio_updates, audio_error = validate_routing_payload(body["audio_config"])
        if audio_error is not None:
            return JSONResponse(
                {"error": "audio_config_invalid", "message": audio_error},
                status_code=400,
            )
        # Compare requested updates against persisted state. ``audio_updates``
        # is keyed by SETTINGS_AUDIO_* names; same as what
        # ``_load_settings_override()`` returns for those keys.
        persisted = _load_settings_override()
        drift = {
            key: {"persisted": persisted.get(key), "requested": value}
            for key, value in audio_updates.items()
            if persisted.get(key) != value
        }
        if drift:
            logger.warning(
                "start_meeting: refusing audio_config drift - caller sent "
                "values that differ from persisted state. Drift: %s",
                drift,
            )
            return JSONResponse(
                {
                    "error": "audio_config_drift",
                    "message": (
                        "The audio_config in this start request differs from "
                        "the persisted route. The meeting-start endpoint is "
                        "no longer allowed to mutate persisted settings - "
                        "PATCH /api/admin/audio/route first to update, then "
                        "retry the start."
                    ),
                    "drift": drift,
                },
                status_code=409,
            )
        # No drift: payload matches persisted, treat as idempotent and
        # fall through to the reconcile below.

    # ── SYNTHETIC INFERENCE PREFLIGHT (W4) ───────────────────────
    # Fail-fast admission gate: confirm that ASR + translate actually
    # respond to a real inference request, not just /v1/models.
    # Today's 2026-04-30 ASR cascade started with a backend whose
    # /health returned 200 + /v1/models returned 200 + inference was
    # wedged. The deep_backend_health gate below catches the first two
    # cases; this preflight catches the third before recording starts.
    # Disabled via SCRIBE_MEETING_PREFLIGHT=0 for emergency operator
    # bypass - see plan W4 + risk-rollback table.
    if os.environ.get("SCRIBE_MEETING_PREFLIGHT", "1") != "0":
        preflight_failure = await _ml._meeting_start_preflight()
        if preflight_failure is not None:
            return preflight_failure

    # ── DEEP HEALTH GATE ──────────────────────────────────────────
    # Force a fresh check (bypass cache) - don't use a stale reading to
    # decide whether to start a meeting. Only ASR + Translate block
    # start; diarize, furigana, and TTS self-heal if still warming.
    health = await _deep_backend_health(force=True)
    REQUIRED = ["asr", "translate"]
    not_ready = [
        (name, health.get(name, {}).get("detail") or "not ready")
        for name in REQUIRED
        if not health.get(name, {}).get("ready")
    ]
    if not_ready:
        logger.warning(
            "Refusing to start meeting - required backends not ready: %s",
            not_ready,
        )
        return JSONResponse(
            {
                "error": "Backends not ready",
                "not_ready": [{"backend": name, "detail": detail} for name, detail in not_ready],
                "message": (
                    "Required backends ("
                    + ", ".join(n.upper() for n in REQUIRED)
                    + ") are not ready yet. Wait for them to finish loading, then retry."
                ),
            },
            status_code=503,
        )

    # Reset the soft input mute. The mute is meeting-scoped runtime
    # state - a stale toggle from a previous meeting must never quietly
    # suppress a fresh recording. See ``audio.audio_routing`` for the
    # gates that consume this flag.
    state.mic_input_muted = False

    # ── ATOMIC AUDIO RECONCILE (W4) ──────────────────────────────
    # Apply the persisted routing to the live subsystem. If the caller
    # provided an explicit ``audio_config`` and reconcile fails, refuse
    # the start so the operator can fix routing before recording. If
    # no explicit config (operator clicked Start on the legacy
    # browser-mic path) and reconcile fails, proceed with a soft
    # warning on the response - recording from the browser mic is
    # still possible without local audio devices.
    from meeting_scribe.audio.audio_routing import reconcile_audio_routing

    audio_routing_result = await reconcile_audio_routing()
    if not audio_routing_result["ok"] and has_explicit_audio_config:
        return JSONResponse(
            {
                "error": "audio_routing_failed",
                "message": ("Could not apply audio routing - see mic/sink details below."),
                "mic": audio_routing_result["mic"],
                "sink": audio_routing_result["sink"],
            },
            status_code=503,
        )

    if state.current_meeting and state.current_meeting.state in (
        MeetingState.CREATED,
        MeetingState.RECORDING,
    ):
        with suppress(Exception):
            state.storage.transition_state(
                state.current_meeting.meeting_id, MeetingState.INTERRUPTED
            )

    # Drop the outgoing meeting's in-memory slide cursor/deck so it can't bleed
    # into the fresh recording. Per-meeting keying already isolates the new
    # meeting (its own meeting_id gets a fresh state), but clearing the
    # interrupted meeting keeps a stale live pointer out of the state map.
    if state.slide_job_runner is not None and state.current_meeting is not None:
        state.slide_job_runner.clear_active_state(state.current_meeting.meeting_id)

    if state.audio_writer:
        state.audio_writer.close()
        state.audio_writer = None

    # Parse optional language_pair from request body. Accepts 1 or 2 distinct
    # codes - length 1 is a monolingual meeting (no translation work). Invalid
    # values are rejected with 400 rather than silently falling back to the
    # default, so a typo can never masquerade as a valid meeting.
    from meeting_scribe.languages import (
        DEFAULT_LANGUAGE_PAIR,
        is_valid_languages,
        parse_languages_strict,
    )

    language_pair = list(DEFAULT_LANGUAGE_PAIR)
    # ``body`` was parsed once at the top of this handler - see the
    # atomic-audio-config block above. Reuse it here for the language
    # pair branch; ``Request.json()`` cannot be called twice.
    if isinstance(body, dict) and "language_pair" in body:
        lp = body["language_pair"]
        parts: list[str] | None = None
        if isinstance(lp, str):
            parts = parse_languages_strict(lp)
        elif isinstance(lp, list):
            stripped = [str(p).strip() for p in lp]
            parts = stripped if is_valid_languages(stripped) else None
        if parts is None:
            return JSONResponse(
                {
                    "error": "Invalid language_pair",
                    "message": (
                        "language_pair must be 1 or 2 distinct codes from the "
                        "language registry (see GET /api/languages)."
                    ),
                    "received": lp,
                },
                status_code=400,
            )
        language_pair = parts

    # Privacy Mode: decide ONCE at start whether this meeting is ephemeral.
    # Reading it once (not per-write) means a mid-meeting toggle can't
    # produce a half-saved meeting - it takes effect on the next one. The
    # id must be registered BEFORE create_meeting so the first path it
    # builds already resolves to the wiped scratch tree.
    from meeting_scribe.runtime import ephemeral as _ephemeral
    from meeting_scribe.server_support.settings_store import _effective_privacy_mode

    _is_ephemeral = _effective_privacy_mode()

    # Domain correction profile override from the start body. The Dell profile
    # is on by default; this lets a caller opt OUT (e.g. "off"/"none") for a
    # non-Dell meeting. Parsed before meta creation so it persists on meta.json
    # and reprocess honours the same profile.
    _glossary_profile = ""
    if isinstance(body, dict):
        _gp = body.get("glossary_profile")
        if isinstance(_gp, str):
            _glossary_profile = _gp.strip()

    # Host-global GPU admission (A0). Prod reserves + acquires the
    # cross-process lease (effectively non-blocking); a dev sidecar is
    # refused here while prod records, so two front-ends never both drive
    # the shared backends. Gated BEFORE any meeting artifact exists: this
    # used to run after create_meeting + the RECORDING transition + the
    # meeting_started broadcast, so a refusal left state.current_meeting
    # parked in RECORDING (a wedged instance) and popouts told a meeting
    # had started. Refusal here mutates nothing. The in-process gpu_lease
    # further down still arbitrates recording-vs-Phase-B inside this
    # process.
    from meeting_scribe.runtime.gpu_admission import AdmissionRefused, gpu_admission

    try:
        await gpu_admission().acquire("record")
    except AdmissionRefused as exc:
        logger.warning("Refusing to start meeting - GPU held by another instance: %s", exc)
        return JSONResponse(
            {
                "error": "gpu_busy",
                "message": (
                    "The shared GPU is in use by the production instance. "
                    "Recording can start once it is idle."
                ),
            },
            status_code=409,
        )

    _new_meta = MeetingMeta(
        language_pair=language_pair,
        ephemeral=_is_ephemeral,
        glossary_profile=_glossary_profile,
    )
    if _is_ephemeral:
        _ephemeral.mark_ephemeral(_new_meta.meeting_id)
    meta = state.storage.create_meeting(_new_meta)

    # Phase 1 of the JA↔EN translation-quality plan: accept optional
    # ``glossary`` ({source: canonical}) + ``attendees`` ([name, …]) in
    # the start body. Parse into in-memory locals and apply them to the ASR
    # backend directly further down (no disk round-trip), so biasing behaves
    # identically whether or not Privacy Mode is on. For durable meetings we
    # ALSO persist the sidecars (kept for reprocess/export); ephemeral
    # meetings write nothing.
    _glossary: dict[str, str] = {}
    _attendees: list[str] = []
    if isinstance(body, dict):
        glossary_body = body.get("glossary")
        if isinstance(glossary_body, dict):
            _glossary = {str(k): str(v) for k, v in glossary_body.items()}
        attendees_body = body.get("attendees")
        if isinstance(attendees_body, list):
            _attendees = [str(a) for a in attendees_body]
    if not _is_ephemeral:
        if _glossary:
            try:
                state.storage.write_meeting_glossary(meta.meeting_id, _glossary)
            except Exception:
                logger.exception("Failed to persist start-body glossary for %s", meta.meeting_id)
        if _attendees:
            try:
                state.storage.write_meeting_attendees(meta.meeting_id, _attendees)
            except Exception:
                logger.exception("Failed to persist start-body attendees for %s", meta.meeting_id)

    # Fresh start: clear in-memory voice enrollments AND any seat names /
    # enrollment_ids carried over from a previous meeting.
    state.enrollment_store.clear()
    active_layout = _get_draft_layout(_get_session_id(request))
    for seat in active_layout.seats:
        seat.enrollment_id = None
        seat.speaker_name = ""
    _set_draft_layout(_get_session_id(request), active_layout)

    state.storage.save_room_layout(meta.meeting_id, active_layout)
    meeting_dir = state.storage._meeting_dir(meta.meeting_id)
    if _is_ephemeral:
        # Privacy Mode: never persist the speaker store (speakers.json).
        # ``clear()`` does not reset ``_storage_path``, so set it to None
        # explicitly - otherwise a prior durable meeting's path would leak
        # a write. Enrollment reference WAVs are gated in routes/room.py.
        state.enrollment_store._storage_path = None
        logger.info("Privacy Mode: meeting %s is ephemeral - no disk persistence", meta.meeting_id)
    else:
        speakers_path = meeting_dir / "speakers.json"
        state.enrollment_store._storage_path = speakers_path
        state.enrollment_store._persist()
        logger.info(
            "Persisted room layout (%d seats, all reset) + empty speakers to %s",
            len(active_layout.seats),
            meeting_dir,
        )

    state.storage.transition_state(meta.meeting_id, MeetingState.RECORDING)
    state.current_meeting = meta
    state.current_meeting.state = MeetingState.RECORDING
    state.metrics.reset()
    state.metrics.meeting_start = time.monotonic()

    # Glasses lens display: start the sidecar now a meeting is recording.
    # Best-effort - the reconcile itself never raises, but a defensive
    # try/except here means even a future change to that contract can't
    # stall meeting start.
    try:
        from meeting_scribe.glasses_display import (
            ensure_glasses_display_registered,
            start_glasses_watchdog,
        )

        await ensure_glasses_display_registered()
        # In-meeting watchdog: a cheap full reconcile every ~25s so a unit that
        # dies mid-meeting (parent bounce, exhausted crash-loop, manual stop) is
        # restarted instead of staying dark until the next lifecycle event.
        # Production-only (no-op in the dev sidecar); torn down at meeting stop.
        start_glasses_watchdog()
    except Exception:
        logger.exception("glasses display reconcile failed at meeting start (non-fatal)")

    # Broadcast meeting_started so the popout (and the HDMI kiosk mirror)
    # can clear any residual content from a previous meeting AND reset
    # the layout to the default 'translate' preset. Without this signal,
    # stale transcript / slides from the prior meeting linger in the
    # popout DOM until the first new segment arrives - observed during
    # the GB10 HDMI mirror bring-up on 2026-05-14.
    # The glasses lens sidecar reads instance_id + the FROZEN ephemeral flag off
    # this frame to scope where (or whether) it may persist captured lens frames.
    # Both are decided by the server here, so the sidecar never re-derives the
    # privacy decision from settings (a mid-meeting toggle cannot move it).
    from meeting_scribe.runtime.gpu_admission import instance_role

    await _ml._broadcast_json(
        {
            "type": "meeting_started",
            "meeting_id": meta.meeting_id,
            "language_pair": language_pair,
            "instance_id": instance_role(),
            "ephemeral": _is_ephemeral,
        }
    )

    # Recording is sovereign over the GPU. If a prior meeting's Phase B
    # is mid-flight (e.g. running the full diarize HTTP call), this
    # acquire signals preempt and waits up to _PREEMPT_BUDGET_S (1.5 s)
    # for the lease. Bounded - Start's overall latency stays predictable.
    # No-op when SCRIBE_BACKGROUND_FINALIZE=0 (legacy stop blocks until
    # diarize completes; the lease never sees Phase B holding it).
    if _is_background_finalize_enabled():
        from meeting_scribe.runtime.gpu_lease import gpu_lease

        await gpu_lease().acquire_recording()

    # Rotate any live embedded-terminal sessions so they reconnect with
    # the new meeting's history log path.
    try:
        await state._terminal_registry.close_all(reason="meeting_rotation")
    except Exception:
        logger.exception("terminal registry rotation on meeting start failed")

    # Reset ASR backend watchdog state for the new meeting
    if state.asr_backend is not None and hasattr(state.asr_backend, "_last_response_time"):
        state.asr_backend._last_response_time = None
        state.asr_backend._buffer = []
        state.asr_backend._buffer_samples = 0
        state.asr_backend._segment_id = None
        state.asr_backend._base_offset = 0
    # Reset the ASR live recovery + submission tracking so a terminal failure
    # from the previous meeting cannot leak into this one (it would otherwise
    # seed this meeting's recovery with a stale byte-range). Stage 2's durable
    # back-fill obligation lives elsewhere and must NOT be cleared here.
    if state.asr_backend is not None and hasattr(state.asr_backend, "reset_for_new_meeting"):
        state.asr_backend.reset_for_new_meeting()
    if state.asr_backend is not None:
        state.asr_backend.audio_wall_at_start = state.metrics.meeting_start

    # Reset diarization cluster state so that each meeting starts fresh
    if state.diarize_backend is not None and hasattr(state.diarize_backend, "_global_centroids"):
        state.diarize_backend._global_centroids.clear()
        state.diarize_backend._global_centroid_counts.clear()
        state.diarize_backend._next_global_id = 1
        state.diarize_backend._last_mapping.clear()
        state.diarize_backend._result_cache.clear()
        state.diarize_backend._rolling_audio.clear()
        state.diarize_backend._rolling_samples = 0
        state.diarize_backend._rolling_start_sample = 0
        state.diarize_backend._samples_since_flush = 0
        state.diarize_backend._last_emitted_end_ms = 0

    # Reset time-proximity pseudo-speaker state so each meeting starts fresh
    state._last_pseudo_cluster_id = 0
    state._last_pseudo_end_ms = 0
    state._next_pseudo_cluster_id = 100

    # Reset TTS voice cache so last meeting's speakers don't leak in.
    if state.tts_backend is not None and hasattr(state.tts_backend, "reset_voice_cache"):
        state.tts_backend.reset_voice_cache()

    # Seed TTS voice cache from enrollment WAVs as a BACKGROUND task.
    if state.tts_backend is not None and hasattr(state.tts_backend, "seed_voice"):
        _speakers_to_seed = list(state.enrollment_store.speakers.items())
        if _speakers_to_seed:
            asyncio.create_task(
                _seed_tts_from_enrollments_async(_speakers_to_seed),
                name=f"tts-seed-{meta.meeting_id}",
            )

    state.audio_writer = state.storage.open_audio_writer(meta.meeting_id)
    state.meeting_start_time = time.monotonic()

    state.detected_speakers = []
    from meeting_scribe.speaker.verification import SpeakerVerifier

    state.speaker_verifier = SpeakerVerifier(state.enrollment_store)

    logger.info("Audio recording started for %s", meta.meeting_id)
    # Privacy Mode: skip the crash-recovery marker. An ephemeral meeting
    # can't be resumed (nothing is saved), and the marker is a non-wiped
    # temp file - writing the id there would leak it past the meeting.
    if not _is_ephemeral:
        _persist_active_meeting(meta.meeting_id)

    if state._speaker_pulse_task is None or state._speaker_pulse_task.done():
        state._speaker_pulse_task = asyncio.create_task(_speaker_pulse_loop())
    if state._speaker_catchup_task is None or state._speaker_catchup_task.done():
        state._speaker_catchup_task = asyncio.create_task(_speaker_catchup_loop())
    state._eager_summary_cache = None
    state._eager_summary_event_count = 0
    if state._eager_summary_task and not state._eager_summary_task.done():
        state._eager_summary_task.cancel()
    state._eager_summary_task = asyncio.create_task(_eager_summary_loop(meta.meeting_id))

    meeting_languages = list(meta.language_pair)
    if state.translation_queue is not None:
        state.translation_queue.set_languages(meeting_languages)
        state.translation_queue.bind_meeting(
            meta.meeting_id,
            history_maxlen=state.config.live_translate_context_window_ja_en,
            fragment_gated=state.config.live_translate_context_fragment_gated,
            context_directions=state.config.live_translate_context_directions,
        )
    if state.asr_backend is not None:
        state.asr_backend.set_languages(meeting_languages)
        # Phase 1 of the JA↔EN translation-quality plan: splice the
        # per-meeting glossary + attendee names into the live ASR system
        # prompt for contextual biasing. Applied from the in-memory locals
        # parsed at start (NOT read back from the sidecars) so biasing is
        # identical with Privacy Mode on, where nothing is written to disk.
        if hasattr(state.asr_backend, "set_glossary"):
            try:
                state.asr_backend.set_glossary(_glossary)
                if _glossary:
                    logger.info(
                        "ASR glossary loaded: %d term(s) for %s",
                        len(_glossary),
                        meta.meeting_id,
                    )
            except Exception:
                logger.exception("Failed to apply glossary biasing")
        if hasattr(state.asr_backend, "set_attendees"):
            try:
                state.asr_backend.set_attendees(_attendees)
                if _attendees:
                    logger.info(
                        "ASR attendees loaded: %d name(s) for %s",
                        len(_attendees),
                        meta.meeting_id,
                    )
            except Exception:
                logger.exception("Failed to apply attendee biasing")
        # Dell correction profile (canonical-vocab ASR biasing + the
        # deterministic post-ASR mishear correction). ON by default; a meeting
        # opts OUT via start-body glossary_profile in {none, off, disabled} or
        # the global SCRIBE_DELL_GLOSSARY=0 env knob.
        if hasattr(state.asr_backend, "set_dell_profile"):
            try:
                from meeting_scribe import dell_corrections

                _dell_active = dell_corrections.profile_active(
                    {"glossary_profile": _glossary_profile}
                )
                state.asr_backend.set_dell_profile(_dell_active)
                if _dell_active:
                    logger.info("Dell correction profile active for %s", meta.meeting_id)
            except Exception:
                logger.exception("Failed to apply Dell correction profile")

    logger.info("Meeting started: %s", meta.meeting_id)

    # Warm the translate model so the first real utterance doesn't pay
    # the compile/cold-path tax.
    if state.translate_backend is not None and not meta.is_monolingual:
        _warmup_prior_context: list[tuple[str, str]] | None = None
        context_directions = {
            part.strip()
            for part in state.config.live_translate_context_directions.split(",")
            if part.strip()
        }
        if (
            state.config.live_translate_context_window_ja_en > 0
            and f"{meta.language_pair[0]}:{meta.language_pair[1]}" in context_directions
        ):
            _warmup_prior_context = [("warmup ja", "warmup en")]

        async def _warm_translate():
            try:
                await state.translate_backend.translate(
                    "warmup",
                    meta.language_pair[0],
                    meta.language_pair[1],
                    prior_context=_warmup_prior_context,
                )
            except Exception:
                pass  # warmup is best-effort; first real utterance will retry on the live path

        asyncio.create_task(_warm_translate())

    response_body: dict[str, Any] = {
        "meeting_id": meta.meeting_id,
        "state": "recording",
        "resumed": False,
        "language_pair": meta.language_pair,
    }
    # Soft-warning carriage: when no explicit audio_config was sent but
    # reconcile still failed (e.g. operator launched with a stale BT
    # sink in settings.json), surface the result so the UI can render a
    # non-blocking banner without aborting the start.
    if not audio_routing_result["ok"]:
        response_body["audio_routing"] = audio_routing_result
    return JSONResponse(response_body)
