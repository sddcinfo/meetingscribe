"""Staged boot warmup of the inference backends.

The flat ``asyncio.gather`` that warmed every backend at once is replaced by
three ordered stages so the critical live path comes up first and the least
useful backend (TTS) comes up last, only when it is actually wanted:

  1. ASR alone. It is the live path's gate, so nothing shares its stage.
  2. Translate + diarization + name extractor + furigana, together.
  3. TTS, only when ``tts_desired()`` and only after translate is REALLY
     usable (a synthetic completion, not ``/health``).

Each stage runs in its own guard so one stage's failure never blocks the next;
the existing 10 s backend retry loop heals whatever did not come up. Extracted
from ``lifespan._warm_backends`` so the ordering is unit-testable without booting
the whole app.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from meeting_scribe.runtime import state

logger = logging.getLogger(__name__)

# TTS gate: how long to wait for a really-usable translate path before warming
# TTS anyway. TTS only speaks translations, so warming it earlier buys nothing,
# but a broken translate path must never block TTS forever (that is the retry
# loop's job). translate_ready() and /health both lie (2026-07-08 incident: a
# Running pod answered /health + /v1/models 200 while a 1-token completion hung
# past 60 s), so the gate is a synthetic completion, not a liveness ping.
TTS_TRANSLATE_WAIT_CAP_S = 900.0
TTS_TRANSLATE_WAIT_MIN_S = 2.0
TTS_TRANSLATE_WAIT_MAX_S = 20.0


async def warm_backends_staged(
    default_pair: list[str] | tuple[str, ...],
    init_name_extractor: Callable[[], Awaitable[None]],
    init_furigana: Callable[[], Awaitable[None]],
) -> None:
    """Run the three-stage warmup. See module docstring for the ordering."""
    from meeting_scribe.runtime import init as _init
    from meeting_scribe.runtime.translate_ready import ensure_translate_backend_ready
    from meeting_scribe.runtime.tts_ready import ensure_tts_backend_ready, tts_desired

    # Stage 1: ASR alone.
    try:
        await _init.init_asr(default_pair)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("warmup stage 1 (ASR) failed (non-fatal); retry loop heals")

    # Stage 2: translate + diarization + name extractor + furigana, concurrently.
    # Capture the translate result so stage 3 can gate on it. return_exceptions
    # keeps a diarize/name/furigana failure from cancelling its siblings.
    translate_ok = False
    try:
        results = await asyncio.gather(
            ensure_translate_backend_ready(default_pair),
            _init.init_diarization(),
            init_name_extractor(),
            init_furigana(),
            return_exceptions=True,
        )
    except asyncio.CancelledError:
        raise
    else:
        for res in results:
            if isinstance(res, asyncio.CancelledError):
                raise res
            if isinstance(res, BaseException):
                logger.error("warmup stage 2 subtask failed (non-fatal): %r", res)
        translate_ok = results[0] is True

    # Stage 3: TTS, only when spoken output is wanted.
    if tts_desired():
        try:
            await _await_translate_usable(translate_ok)
            await ensure_tts_backend_ready()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("warmup stage 3 (TTS) failed (non-fatal); retry loop heals")


async def _await_translate_usable(stage2_translate_ok: bool) -> None:
    """Bounded, fail-open wait for a really-usable translate path before TTS.

    No-op when stage 2 did not bring translate up (nothing to wait on; the retry
    loop owns healing it). Otherwise polls the synthetic completion probe on a
    capped backoff up to ``TTS_TRANSLATE_WAIT_CAP_S``, then proceeds anyway so a
    still-broken translate path can never block TTS forever.
    """
    if not stage2_translate_ok:
        return

    from meeting_scribe.backends.model_detect import resolve_served_model
    from meeting_scribe.runtime import synthetic_probe as _probe

    translate_url = state.config.translate_vllm_url
    histogram = state.metrics.translate_request_rtt_ms
    deadline = time.monotonic() + TTS_TRANSLATE_WAIT_CAP_S
    interval = TTS_TRANSLATE_WAIT_MIN_S

    while time.monotonic() < deadline:
        model = await resolve_served_model(translate_url) or ""
        if model:
            result = await _probe.translate_synthetic_probe(translate_url, model, histogram)
            if result.ok:
                return
        await asyncio.sleep(interval)
        interval = min(TTS_TRANSLATE_WAIT_MAX_S, interval * 1.5)

    logger.warning(
        "warmup: translate probe never passed within %.0fs; warming TTS anyway",
        TTS_TRANSLATE_WAIT_CAP_S,
    )
