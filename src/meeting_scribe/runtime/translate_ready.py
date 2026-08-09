"""Singleflight bring-up of the shared translate vLLM backend + queue.

meeting-scribe DIALS the ``autosre-vllm-local`` deployment (:8010, Qwen3.6-35B)
for live translation, slide translation, summaries, and name extraction. That
deployment is owned by the autosre chart, not started by meeting-scribe. If it
is scaled to 0 (idle teardown, fresh box, autoswe took the GPU), nothing brings
it back and every meeting-start translate gate eventually 503s.

``ensure_translate_backend_ready`` makes bring-up the DEFAULT: it scales the
deployment up (prod only, never from a dev sidecar), builds the in-process
backend client via ``init.init_translation``, and creates the
``state.translation_queue`` the live pipeline submits to. Endpoint health is NOT
sufficient on its own: the pipeline only enqueues translations when
``state.translation_queue`` exists, so a probe-healthy-but-uninitialized backend
would let a meeting start and silently produce no translations / room TTS. Both
the backend client AND the queue must be present.

A single attempt does scale + one init + queue build. A cold 35B takes minutes
to load, so the first attempts after a scale-up legitimately fail at init; the
existing 10 s backend retry loop (``init.retry_failed_backends``) re-kicks until
the endpoint answers. The scale itself is a no-op once replicas are up, so the
re-kicks never bounce a warming model.

Wiring:
* background warmup (``runtime.lifespan._warm_backends``): awaits the bring-up;
* backend retry loop + meeting-start preflight: call the non-blocking
  ``ensure_translate_bringup_started`` kick, which must not block for the minutes
  a cold scale-up costs.
It is NEVER on a boot ExecStartPre and NEVER gates systemd READY.
"""

from __future__ import annotations

import asyncio
import logging

from meeting_scribe.runtime import state

logger = logging.getLogger(__name__)

# The shared translate deployment (autosre chart). Mirrors AUTOSRE_PINS in
# ``k3s._pins``; the IP is pinned there, the name/namespace here.
_TRANSLATE_NAMESPACE = "autosre"
_TRANSLATE_DEPLOY = "autosre-vllm-local"

# Lazily-created so importing this module never touches a running event loop.
_lock_obj: asyncio.Lock | None = None
_bringup_task: asyncio.Task[bool] | None = None


def _lock() -> asyncio.Lock:
    global _lock_obj
    if _lock_obj is None:
        _lock_obj = asyncio.Lock()
    return _lock_obj


def translate_ready() -> bool:
    """True only when BOTH the in-process backend client and the queue exist.

    Endpoint health is intentionally excluded: the live pipeline submits
    translations through ``state.translation_queue`` alone, so a probe-healthy
    backend with no queue produces zero translations. Both must be present.
    """
    return state.translate_backend is not None and state.translation_queue is not None


async def _start_translation_queue(default_pair: list[str] | tuple[str, ...]) -> None:
    """Build + start ``state.translation_queue`` against the live backend (idempotent)."""
    from meeting_scribe.pipeline.transcript_event import _broadcast_translation
    from meeting_scribe.translation.queue import TranslationQueue

    if state.translate_backend is None or not state.config.translate_enabled:
        return
    if state.translation_queue is not None:
        return
    queue = TranslationQueue(
        maxsize=state.config.translate_queue_maxsize,
        concurrency=state.config.translate_queue_concurrency,
        timeout=state.config.translate_timeout_seconds,
        on_result=_broadcast_translation,
        languages=default_pair,
    )
    await queue.start(state.translate_backend)
    state.translation_queue = queue


async def _scale_translate_deploy_up() -> None:
    """Prod-only: scale ``autosre-vllm-local`` to 1 when idle-scaled to 0.

    A dev sidecar shares this deployment and must NEVER mutate it, so the scale
    is gated on ``not dev_no_backend_recovery()``. Best-effort: a scale failure
    (kubectl missing, RBAC, deploy absent) is logged, and the init path still
    tries the endpoint - the deployment may already be up out-of-band.
    """
    from meeting_scribe.runtime.gpu_admission import dev_no_backend_recovery

    if dev_no_backend_recovery():
        logger.debug("dev sidecar: skipping translate deploy scale-up (shared backend)")
        return
    from meeting_scribe.k3s._core import scale_deploy_up

    try:
        ok, detail = await asyncio.to_thread(
            scale_deploy_up, _TRANSLATE_NAMESPACE, _TRANSLATE_DEPLOY, 1
        )
        (logger.info if ok else logger.warning)("translate deploy scale-up: %s", detail)
    except Exception:
        logger.warning("translate deploy scale-up raised (non-fatal)", exc_info=True)


async def ensure_translate_backend_ready(
    default_pair: list[str] | tuple[str, ...] = ("en", "ja"),
) -> bool:
    """Bring the shared translate backend + queue fully up. Singleflight, idempotent.

    Returns True once both the in-process backend client and the queue exist.
    A no-op (fast True) when already ready, so a warm 35B is never bounced.
    One attempt: prod-only scale-up, then ``init_translation``, then the queue.
    Concurrent callers coalesce on the lock; the existing 10 s retry loop re-kicks
    until a cold endpoint answers.
    """
    from meeting_scribe.runtime import init as _init

    if not state.config.translate_enabled:
        return False
    if translate_ready():
        return True
    async with _lock():
        # Re-check under the lock: a coalesced caller may have just finished.
        if translate_ready():
            return True
        await _scale_translate_deploy_up()
        if state.translate_backend is None:
            await _init.init_translation(default_pair)
        if state.translate_backend is not None and state.translation_queue is None:
            await _start_translation_queue(default_pair)
        if translate_ready():
            logger.info("Translate backend + queue ready")
        return translate_ready()


def ensure_translate_bringup_started(
    default_pair: list[str] | tuple[str, ...] = ("en", "ja"),
) -> None:
    """Kick a background bring-up if one is not already in flight. Non-blocking.

    For callers that must not block for the minutes a cold 35B scale-up costs:
    the meeting-start preflight (an interactive request) and the multi-backend
    retry loop (which still has ASR/TTS/diarize to service). The bring-up runs
    under the same singleflight lock, so this coalesces with any in-flight attempt
    and is a no-op when translate is already ready.
    """
    global _bringup_task

    if not state.config.translate_enabled or translate_ready():
        return
    if _bringup_task is not None and not _bringup_task.done():
        return
    _bringup_task = asyncio.create_task(
        ensure_translate_backend_ready(default_pair), name="translate-bringup"
    )
