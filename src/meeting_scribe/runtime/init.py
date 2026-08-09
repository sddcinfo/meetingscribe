"""Backend initialization helpers + the post-startup retry loop.

Five entry points:

* ``init_asr`` - Qwen3-ASR vLLM backend (the only ASR path on GB10).
* ``init_diarization`` - pyannote sortformer backend (optional).
* ``init_translation`` - vLLM translation backend with a warm-up
  request that uses an extended client timeout so model
  compilation doesn't time out during cold start.
* ``init_tts`` - Qwen3-TTS backend; tolerates up to 30 s of "not
  ready" while the container loads.
* ``retry_failed_backends`` - long-lived loop that retries each
  failed backend every 10 s and watches healthy backends for the
  ``degraded`` flag (CUDA crash recovery via container restart).

These all live module-scope (not nested inside ``lifespan``) so the
retry loop can call them after lifespan startup has returned. A 2026
incident was caused by a nested-vs-module name shadow that left
TTS / diarization permanently dead if they missed the initial 30 s
window - the retry loop only saw the broken ``NameError`` debug log.

The transcript-event callback (``_process_event``) is imported lazily
inside ``init_asr`` so this module doesn't pull in the live transcript
pipeline at import time. The translate backend + queue bring-up (scale,
init, queue) lives in ``runtime.translate_ready``; the retry loop here
just kicks it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque

import httpx

from meeting_scribe.runtime import state
from meeting_scribe.server_support.backend_health import _restart_container
from meeting_scribe.tts.worker import _start_tts_worker

logger = logging.getLogger(__name__)

# Boot-time ASR warmup gets a generous budget: it runs in the background
# warmup task (never blocks systemd READY), and a cold Qwen3-ASR compile can
# take ~15s, so a short probe timeout would abort before the model is warm.
_ASR_WARMUP_TIMEOUT_S = 60.0


def _tts_restart_containers() -> tuple[str, ...]:
    """Containers to restart when TTS marks itself degraded.

    GB10 reliability mode owns one resident compose service. If an operator
    points ``SCRIBE_TTS_VLLM_URL`` at an experimental external pool, we still
    only restart the managed local service unless they explicitly override
    ``SCRIBE_TTS_RESTART_CONTAINERS``.
    """
    raw = os.environ.get("SCRIBE_TTS_RESTART_CONTAINERS")
    if raw:
        return tuple(name.strip() for name in raw.split(",") if name.strip())

    urls = []
    if state.tts_backend is not None:
        urls = list(getattr(state.tts_backend, "_urls", []) or [])
    if not urls:
        configured = state.config.tts_vllm_url or ""
        urls = [part.strip() for part in configured.split(",") if part.strip()]

    return ("scribe-tts",)


async def init_tts() -> None:
    """Initialize the TTS backend.

    Module-scope so ``retry_failed_backends`` can call it after
    lifespan startup has returned. The retry loop used to reference
    a nested version of this function that did not exist at module
    scope, which silently raised NameError and left TTS permanently
    dead if it missed the initial 30 s startup window.

    Idempotent: a successful call sets ``state.tts_backend`` /
    ``state.tts_semaphore`` and starts the FIFO TTS worker. If
    ``state.tts_backend`` is already set we are a no-op.
    """
    if state.tts_backend is not None:
        return
    try:
        from meeting_scribe.backends.tts_qwen3 import Qwen3TTSBackend

        tts_url = state.config.tts_vllm_url or (
            state.config.translate_vllm_url if state.config.translate_backend == "vllm" else None
        )
        tts = Qwen3TTSBackend(vllm_url=tts_url or None)
        # Retry: TTS container may still be starting during parallel init.
        for attempt in range(15):
            await tts.start()
            if tts.available:
                state.tts_backend = tts
                state.tts_semaphore = asyncio.Semaphore(1)
                _start_tts_worker()
                logger.info("TTS backend ready (url=%s)", tts_url)
                await _warm_tts(tts)
                return
            last_err = getattr(tts, "_last_error", None)
            if attempt < 14:
                logger.info(
                    "TTS not ready (attempt %d/15, last_error=%r), retrying in 2s...",
                    attempt + 1,
                    last_err,
                )
                await asyncio.sleep(2)
        logger.warning(
            "TTS disabled: not available after 30s of retries (last_error=%r)",
            getattr(tts, "_last_error", None),
        )
    except Exception as e:
        logger.warning("TTS disabled: %r", e, exc_info=True)


async def _warm_tts(tts) -> None:
    """Warm TTS with one real synth so the first meeting doesn't pay the cold
    compile (measured ~8s vs ~0.8s warm).

    Goes through the live backend client (``synthesize``), which acquires
    ``gpu_admission()`` and runs at vLLM ``priority: -10`` on the same
    ``/v1/audio/speech[/stream]`` path real meetings use, so a dev-sidecar
    warmup can never steal the GPU from prod. The language must be a TTS-native
    ISO code (``en``), not a display name: the backend gates on
    ``languages.is_tts_native`` and ``studio_voice_for`` is keyed by code.
    Empty audio counts as a miss (the backend can return a zero-length array
    without raising, and recording success then would mask a TTS that never
    warmed). Best-effort and non-fatal, mirroring the ASR/translate warmup.
    """
    from meeting_scribe.backends.tts_voices import studio_voice_for

    language = "en"
    voice = studio_voice_for(language)
    w0 = time.monotonic()
    try:
        audio = await tts.synthesize("Ready.", language, studio_voice=voice)
        if audio is not None and getattr(audio, "size", 0) > 0:
            state.metrics.tts_warmup_ms = (time.monotonic() - w0) * 1000
            logger.info("TTS warmup ok in %.0fms", state.metrics.tts_warmup_ms)
        else:
            logger.warning("TTS warmup produced no audio (non-fatal); first synth may be slow")
    except Exception as e:
        logger.warning("TTS warmup failed (non-fatal): %s", e)


def project_diarize_runtime_config(cfg) -> None:
    """Overwrite ``cfg.diarize_enabled`` / ``cfg.diarize_url`` from runtime-config.

    The web Settings toggle is authoritative and persists to
    ``runtime-config.json``; the static ``ServerConfig`` env values are only a
    boot fallback. Projecting the persisted truth onto the live ``cfg`` keeps
    the 10+ in-process readers of ``state.config.diarize_*`` (health, finalize,
    GPU-abort wiring, meeting flows) consistent with the toggle - both at cold
    start (called from ``lifespan`` before that wiring captures the URL) and on
    every reconcile. No-op for unset knobs, so env stays the fallback.
    """
    from meeting_scribe import runtime_config

    enabled = runtime_config.get("diarize_enabled", None)
    if enabled is not None:
        cfg.diarize_enabled = bool(enabled)
    url = runtime_config.get("diarize_url", None)
    if url:
        cfg.diarize_url = str(url)


async def init_diarization() -> None:
    """Initialize the diarization backend. Module-scope for the retry loop.

    See ``init_tts`` for why this was extracted from its previous
    nested definition inside ``lifespan``.
    """
    from meeting_scribe import runtime_config

    if state.diarize_backend is not None:
        return
    if not runtime_config.get("diarize_enabled", state.config.diarize_enabled):
        return
    try:
        from meeting_scribe.backends.diarize_sortformer import SortformerBackend
        from meeting_scribe.speaker.verification import SpeakerVerifier

        verifier = SpeakerVerifier(state.enrollment_store)
        # Rolling-window diarization config:
        # window_seconds=16 - pyannote needs ~15 s of multi-speaker audio
        # to separate clusters; shorter chunks collapse everything into
        # one. flush_interval_seconds=4 - re-diarize every 4 s of new
        # audio; each flush re-runs the FULL window so pyannote always
        # has context. max_speakers=6 - typical 4-6 person meetings.
        diarize_be = SortformerBackend(
            url=runtime_config.get("diarize_url", state.config.diarize_url),
            verifier=verifier,
            flush_interval_seconds=4.0,
            window_seconds=16.0,
        )
        await diarize_be.start(max_speakers=6)
        state.diarize_backend = diarize_be
        logger.info("Diarization backend ready")
    except Exception as e:
        logger.warning("Diarization disabled: %r", e, exc_info=True)


async def reconcile_diarization() -> None:
    """Converge the in-process diarization backend to the runtime-config truth.

    Invoked from the SIGHUP handler (both serve modes) and as a recovery-loop
    backstop. Makes a persisted toggle take effect WITHOUT a process restart:

      1. Project the runtime-config values onto ``state.config`` so every live
         reader sees the toggle.
      2. desired-on & no backend  → ``init_diarization()``.
      3. desired-off & backend up → ``stop()`` + clear (the live path degrades
         gracefully once the client is None).

    The pyannote *pod* teardown (helm) is the route/CLI's job; this only owns
    the in-process backend object. Idempotent.
    """
    from meeting_scribe import runtime_config

    project_diarize_runtime_config(state.config)
    desired = bool(runtime_config.get("diarize_enabled", state.config.diarize_enabled))
    if desired and state.diarize_backend is None:
        logger.info("reconcile: diarization enabled - initializing backend")
        await init_diarization()
    elif not desired and state.diarize_backend is not None:
        logger.info("reconcile: diarization disabled - stopping backend")
        backend, state.diarize_backend = state.diarize_backend, None
        try:
            await backend.stop()
        except Exception:
            logger.warning("reconcile: diarization backend stop() failed", exc_info=True)


def _diarization_pod_teardown_pending() -> bool:
    """True when diarization is disabled but the pyannote pod is still deployed.

    Signals a deferred teardown (a full-audio job held the in-use lease when the
    operator disabled). The recovery loop retries while this holds.
    """
    from meeting_scribe import runtime_config
    from meeting_scribe.infra import deployment

    desired = bool(runtime_config.get("diarize_enabled", state.config.diarize_enabled))
    return (not desired) and deployment.pyannote_overlay_enabled()


async def _retry_deferred_diarization_teardown() -> None:
    """Off-loop retry of a deferred pyannote pod teardown.

    The gate probe is non-blocking, so this is cheap while a job still holds the
    lease; it only runs the ~1-2 min helm teardown once the lease frees.
    """
    # A0d: tearing down the shared pyannote pod is exactly what a dev sidecar
    # must never do. Skip it; the prod instance owns shared-backend lifecycle.
    from meeting_scribe.runtime.gpu_admission import dev_no_backend_recovery

    if dev_no_backend_recovery():
        logger.debug("dev sidecar: skipping deferred diarization pod teardown (A0d)")
        return

    from meeting_scribe.infra import deployment

    try:
        torn_down = await asyncio.to_thread(deployment.apply_diarization_disable_teardown)
        if torn_down:
            logger.info("Deferred diarization pod teardown completed")
    except Exception:
        logger.warning("Deferred diarization teardown retry failed", exc_info=True)


async def init_translation(
    default_pair: list[str] | tuple[str, ...] = ("en", "ja"),
) -> None:
    """Initialize the translation backend based on ``state.config``."""
    if not state.config.translate_enabled:
        return

    t0 = time.monotonic()
    try:
        from meeting_scribe.backends.translate_vllm import VllmTranslateBackend

        # Realtime URL (smaller live-path model, optional) takes precedence
        # over the main translate URL.
        realtime_url = state.config.translate_realtime_vllm_url or state.config.translate_vllm_url
        be = VllmTranslateBackend(
            base_url=realtime_url,
            model=state.config.translate_vllm_model or None,
        )
        await be.start()
        # First request may be slow (model compilation/warmup) - use
        # extended timeout.
        old_client = be._client
        be._client = httpx.AsyncClient(timeout=120.0)
        if old_client:
            await old_client.aclose()
        warmup = await be.translate("Hello", default_pair[1], default_pair[0])
        await be._client.aclose()
        be._client = httpx.AsyncClient(timeout=be._timeout)
        state.metrics.translate_warmup_ms = (time.monotonic() - t0) * 1000
        state.translate_backend = be
        logger.info(
            "Translation: vLLM (%.0fms, test: 'Hello' → '%s')",
            state.metrics.translate_warmup_ms,
            warmup[:30],
        )
    except Exception as e:
        logger.warning("Translation vLLM backend failed: %s", e)


async def init_asr(
    default_pair: list[str] | tuple[str, ...] = ("en", "ja"),
) -> None:
    """Initialize the Qwen3-ASR vLLM backend.

    The only ASR path on GB10 - the WhisperLiveKit fallback was
    removed 2026-04-13.
    """
    from meeting_scribe.backends.asr_vllm import VllmASRBackend
    from meeting_scribe.pipeline.transcript_event import _process_event

    be = VllmASRBackend(
        base_url=state.config.asr_vllm_url,
        languages=default_pair,
    )
    be.set_event_callback(_process_event)
    t0 = time.monotonic()
    try:
        await be.start()
    except Exception as e:
        logger.warning("vLLM ASR failed to start: %s", e)
        return
    state.metrics.asr_load_ms = (time.monotonic() - t0) * 1000
    state.asr_backend = be
    logger.info("ASR: vLLM Qwen3-ASR loaded in %.0fms", state.metrics.asr_load_ms)

    # Warm the ASR model with one synthetic transcription so the FIRST real
    # meeting doesn't pay the cold kernel/graph compile (~15s) inside the
    # meeting-start preflight gate. ``be.start()`` only does /health + /v1/models,
    # which connects but does not compile, so without this the first inference
    # is the meeting-start probe and the operator waits. Mirrors
    # init_translation's warmup. Best-effort: a failure is non-fatal (the
    # meeting-start preflight still gates readiness), we just lose the head start.
    # Runs on the retry path too, since retry_failed_backends re-calls init_asr.
    if be._model:
        from meeting_scribe.runtime.synthetic_probe import asr_synthetic_probe

        w0 = time.monotonic()
        try:
            res = await asr_synthetic_probe(
                be._base_url, be._model, deque(), timeout_override_s=_ASR_WARMUP_TIMEOUT_S
            )
            state.metrics.asr_warmup_ms = (time.monotonic() - w0) * 1000
            logger.info(
                "ASR warmup %s in %.0fms",
                "ok" if res.ok else f"not-ok ({res.detail})",
                state.metrics.asr_warmup_ms,
            )
        except Exception as e:
            logger.warning("ASR warmup failed (non-fatal): %s", e)


async def retry_failed_backends(
    default_pair: list[str] | tuple[str, ...],
) -> None:
    """Background task: periodically retry init for backends that failed at startup.

    Checks every 10 s. Stops retrying each backend once it succeeds.
    Handles the case where containers are still loading when the
    server starts AND the case where a healthy backend goes
    ``degraded`` mid-meeting (CUDA crash) - the latter triggers a
    container restart through ``_restart_container``.
    """
    from meeting_scribe.runtime.translate_ready import (
        ensure_translate_bringup_started,
        translate_ready,
    )

    while True:
        await asyncio.sleep(10)
        try:
            # Translate bring-up is the DEFAULT (scale the shared autosre-vllm-local
            # up + build the in-process backend + queue), routed through the
            # non-blocking kick so this multi-backend loop is never parked for the
            # minutes a cold 35B scale-up costs. The kick coalesces under a
            # singleflight lock and no-ops once both backend + queue exist.
            if not translate_ready() and state.config.translate_enabled:
                ensure_translate_bringup_started(default_pair)

            # Read the live (runtime-config) desire, not the stale startup
            # value, so a web/CLI toggle converges here even if the SIGHUP
            # reconcile raced. Projects runtime-config onto state.config too.
            from meeting_scribe import runtime_config

            project_diarize_runtime_config(state.config)
            diarize_desired = bool(
                runtime_config.get("diarize_enabled", state.config.diarize_enabled)
            )
            if state.diarize_backend is None and diarize_desired:
                # Without the gate, a deployment with diarization off and no
                # service retries init forever against a dead endpoint - log
                # spam + a pointless connect every cycle.
                logger.info("Retrying diarization backend init...")
                await init_diarization()
                if state.diarize_backend:
                    logger.info("Diarization backend recovered")
            elif state.diarize_backend is not None and not diarize_desired:
                # Teardown backstop: operator disabled diarization but the
                # backend is still up (a SIGHUP reconcile was missed). Stop it.
                logger.info("Diarization disabled - stopping backend (recovery loop)")
                await reconcile_diarization()
            elif not diarize_desired and _diarization_pod_teardown_pending():
                # Pod teardown was deferred (a full-audio job held the lease).
                # Retry now; the gate is cheap + non-blocking when still in use.
                await _retry_deferred_diarization_teardown()
            elif getattr(state.diarize_backend, "degraded", False):
                # Backend exists but CUDA crashed - check if container restarted
                try:
                    healthy = await state.diarize_backend.check_health()
                    if healthy:
                        logger.info("Diarization recovered from degraded state")
                    else:
                        await _restart_container("scribe-diarization")
                except Exception:
                    await _restart_container("scribe-diarization")

            if state.tts_backend is None:
                # TTS is brought up ON DEMAND (interpretation / audio-out / local
                # sink). When wanted, kick the non-blocking bring-up (scale
                # meeting-scribe-tts up + init_tts), routed through the singleflight
                # so this loop is never parked for the cold TTS scale-up + graph
                # capture. When NOT wanted, TTS stays idle-scaled and we do nothing,
                # so a deliberately-zeroed deployment is not retry-stormed.
                from meeting_scribe.runtime.tts_ready import (
                    ensure_tts_bringup_started,
                    tts_desired,
                )

                if tts_desired():
                    ensure_tts_bringup_started()
            elif state.tts_backend.degraded:
                # TTS containers can report /health=200 while synthesis
                # returns CUDA 500s. Treat degraded as requiring container
                # restarts; shallow health is not a recovery signal here.
                containers = _tts_restart_containers()
                logger.warning("TTS degraded; restarting TTS containers: %s", ", ".join(containers))
                restarted = False
                for container_name in containers:
                    restarted = await _restart_container(container_name) or restarted
                if restarted:
                    reset = getattr(state.tts_backend, "reset_failure_state_after_restart", None)
                    if reset is not None:
                        await reset()
                    logger.info("TTS failure state reset after container restart")

            if state.asr_backend is None:
                logger.info("Retrying ASR backend init...")
                await init_asr(default_pair)
                if state.asr_backend:
                    logger.info("ASR backend recovered")

            # Continuous background health polling [Phase 2]: keep
            # looping for the whole process lifetime so we detect
            # late failures (e.g. TTS container CUDA dispatch failure
            # mid-meeting) and auto-recover via the existing
            # degraded-check paths above. The old "return on
            # all-ready" branch was removed - it silenced every
            # post-startup regression.
        except Exception as e:
            # Upgraded from debug → warning: this handler previously
            # hid real failures (including NameError from the dead
            # `_init_tts`/`_init_diarization` references that silently
            # broke TTS/diarization recovery forever). If you land
            # here, the retry loop is not actually retrying - fix the
            # caller, don't just accept the log line.
            logger.warning("Backend retry error: %r", e, exc_info=True)
