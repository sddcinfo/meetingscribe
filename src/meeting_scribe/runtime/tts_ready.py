"""Singleflight, demand-gated bring-up of the TTS backend + worker.

TTS (the ``meeting-scribe-tts`` deployment, :8002, Qwen3-TTS) is loaded ONLY when
spoken output is actually wanted: room interpretation enabled, the local room
sink active, or a live audio-out listener connected. On the GB10's unified memory
this matters: TTS's cold CUDA-graph capture spikes its GPU allocation, and when
that competes with the ASR backend for the shared pool the driver denies ASR
allocations (NV_ERR_NO_MEMORY) and ASR stalls. Keeping TTS idle-scaled to 0 until
it is demanded keeps that spike out of contention for meetings that never speak.

Mirrors ``runtime/translate_ready.py``: the deployment is scaled up (prod only,
never from a dev sidecar), then the in-process backend + FIFO worker are built via
``init.init_tts``. When TTS is NOT desired, bring-up and the backend retry loop are
no-ops, so an intentionally idle-scaled deployment is never bounced and the retry
loop never storms against a deployment that is meant to be at 0.

Wiring:
* background warmup (``runtime.lifespan._warm_backends``): awaits the bring-up
  (a fast no-op when TTS is not desired at boot);
* backend retry loop + meeting-start preflight: call the non-blocking
  ``ensure_tts_bringup_started`` kick, which must not park those loops for the
  seconds a cold TTS scale-up + graph capture costs.
It NEVER gates systemd READY and is NEVER on a boot ExecStartPre.
"""

from __future__ import annotations

import asyncio
import logging

from meeting_scribe.runtime import state

logger = logging.getLogger(__name__)

# The TTS deployment (meeting-scribe chart). Mirrors the pinned ClusterIP in
# cluster_ips (K3S_TTS_URL); the name/namespace live here.
_TTS_NAMESPACE = "meeting-scribe"
_TTS_DEPLOY = "meeting-scribe-tts"

# Lazily-created so importing this module never touches a running event loop.
_lock_obj: asyncio.Lock | None = None
_bringup_task: asyncio.Task[bool] | None = None


def _lock() -> asyncio.Lock:
    global _lock_obj
    if _lock_obj is None:
        _lock_obj = asyncio.Lock()
    return _lock_obj


def tts_desired() -> bool:
    """True when spoken output is wanted, so TTS should be resident.

    Sources of demand: bidirectional room interpretation enabled, the local room
    sink active (GB10 speaker), or a live audio-out listener connected. When all
    are false TTS is intentionally idle-scaled and bring-up/retry is a no-op.
    """
    from meeting_scribe.audio.local_sink import should_enable_local_sink
    from meeting_scribe.server_support.settings_store import _effective_interpretation_enabled

    if _effective_interpretation_enabled():
        return True
    if should_enable_local_sink():
        return True
    return bool(state._audio_out_prefs)


def tts_ready() -> bool:
    """True only when the in-process TTS backend exists and reports available."""
    return state.tts_backend is not None and getattr(state.tts_backend, "available", False)


async def _scale_tts_deploy_up() -> None:
    """Prod-only: scale ``meeting-scribe-tts`` to 1 when idle-scaled to 0.

    A dev sidecar shares this deployment and must NEVER mutate it, so the scale is
    gated on ``not dev_no_backend_recovery()``. Best-effort: a scale failure
    (kubectl missing, RBAC, deploy absent) is logged, and the init path still tries
    the endpoint - the deployment may already be up out-of-band.
    """
    from meeting_scribe.runtime.gpu_admission import dev_no_backend_recovery

    if dev_no_backend_recovery():
        logger.debug("dev sidecar: skipping TTS deploy scale-up (shared backend)")
        return
    from meeting_scribe.k3s._core import scale_deploy_up

    try:
        ok, detail = await asyncio.to_thread(scale_deploy_up, _TTS_NAMESPACE, _TTS_DEPLOY, 1)
        (logger.info if ok else logger.warning)("TTS deploy scale-up: %s", detail)
    except Exception:
        logger.warning("TTS deploy scale-up raised (non-fatal)", exc_info=True)


async def ensure_tts_backend_ready() -> bool:
    """Bring the TTS backend + worker up when demanded. Singleflight, idempotent.

    A fast no-op (False) when TTS is not desired, so an idle-scaled deployment is
    never bounced. A fast True when already ready, so a warm backend is never
    bounced. One attempt: prod-only scale-up, then ``init_tts`` (which starts the
    FIFO worker + warms). Concurrent callers coalesce on the lock; the 10 s backend
    retry loop re-kicks until a cold endpoint answers.
    """
    from meeting_scribe.runtime import init as _init

    if not tts_desired():
        return False
    if tts_ready():
        return True
    async with _lock():
        # Re-check under the lock: a coalesced caller may have just finished.
        if tts_ready():
            return True
        await _scale_tts_deploy_up()
        await _init.init_tts()
        if tts_ready():
            logger.info("TTS backend + worker ready (on demand)")
        return tts_ready()


def ensure_tts_bringup_started() -> None:
    """Kick a background TTS bring-up if one is not already in flight. Non-blocking.

    For callers that must not park for the seconds a cold TTS scale-up + CUDA-graph
    capture costs: the meeting-start preflight and the multi-backend retry loop. The
    bring-up runs under the same singleflight lock, so this coalesces with any
    in-flight attempt and is a no-op when TTS is not desired or already ready.
    """
    global _bringup_task

    if not tts_desired() or tts_ready():
        return
    if _bringup_task is not None and not _bringup_task.done():
        return
    _bringup_task = asyncio.create_task(ensure_tts_backend_ready(), name="tts-bringup")
