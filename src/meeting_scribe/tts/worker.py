"""TTS worker pool - semaphore-first synthesis under deadline budgets.

Six entry points cover the full path from "translation finished" to
"audio fanned out":

* ``_tts_outstanding`` - total in-flight + queued, used by both
  producer gates and the health evaluator.
* ``_enqueue_tts`` - producer gate. Three drops happen here:
  missing-origin, whitelist filler, and stale-on-enqueue.
* ``_start_tts_worker`` - idempotent setup of queue + container
  semaphore + worker pool. Spawns ``state.TTS_WORKER_COUNT`` parallel
  workers under ``state.TTS_CONTAINER_MAX_CONCURRENCY``.
* ``_tts_worker_loop`` - semaphore-first dequeue body. Acquires the
  container semaphore BEFORE pulling an item, so parked workers hold
  nothing.
* ``_record_segment_lag`` - segment-level lag histograms recorded
  exactly once per segment, BEFORE fan-out.
* ``_do_tts_synthesis`` - inner synthesis: text capping, pre-synth
  budget check, deadline-aware ``wait_for``, post-synth re-check,
  one-shot WAV fan-out.

Pulled out of ``server.py`` once the TTS runtime handles + pipeline
config constants moved to ``runtime.state``. Tests still call
``server._enqueue_tts`` / ``server._record_segment_lag`` etc. via a
re-export in server.py, so no test churn from this extraction.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time

import numpy as np

from meeting_scribe.audio.output_pipeline import _send_audio_to_listeners
from meeting_scribe.backends.tts_qwen3 import TtsBackendBusy
from meeting_scribe.runtime import state
from meeting_scribe.server_support.metrics_helpers import _percentile
from meeting_scribe.server_support.translation_demand import _norm_lang

logger = logging.getLogger(__name__)


# Hard TTS lag cap. Deadline = tts_origin + this value, where
# tts_origin is translation.completed_at (upstream-aware anchor).
#
# GB10 observations from 2026-05-08: the reliable baseline Qwen3-TTS path
# commonly takes 6-8s and can exceed that under GPU/memory pressure. Keep the
# default bounded, but give the backend enough room to deliver instead of
# falsely declaring "TTS stalled" on useful segments. Deployments can tighten
# this with SCRIBE_TTS_MAX_SPEECH_LAG_S.
_TTS_MAX_SPEECH_LAG_S = float(os.environ.get("SCRIBE_TTS_MAX_SPEECH_LAG_S", "15.0"))

# Slack threshold at the producer gate - drop if less than this much
# of the deadline remains when the event arrives AND there is real
# outstanding work.
_TTS_PRODUCER_MIN_SLACK_S = 0.5

# Size-aware wait_for ceiling: base + per-char budget. A 25-char
# segment gets ~8.75 s, a 300-char (MAX_TTS_CHARS) segment gets 23 s.
# The effective timeout used in wait_for is min(size_timeout,
# max(0.2, deadline - now)) so the deadline always wins - see
# [P1-1-i2].
#
# Bumped 2026-05-08 for the GB10 baseline backend. Short utterances were
# timing out at 8s even though the containers were still making progress.
_TTS_SYNTH_TIMEOUT_BASE_S = float(os.environ.get("SCRIBE_TTS_SYNTH_TIMEOUT_BASE_S", "12.0"))
_TTS_SYNTH_TIMEOUT_PER_CHAR_S = float(os.environ.get("SCRIBE_TTS_SYNTH_TIMEOUT_PER_CHAR_S", "0.05"))

# Whitelist of acknowledgment tokens that should be dropped as
# "filler" when the pipeline has real outstanding work. [P2-2-i1] -
# char-length was too aggressive and would swallow "No", "Stop",
# names. Env-configurable.
_TTS_ACK_WHITELIST: frozenset[str] = frozenset(
    {
        "はい",
        "うん",
        "ええ",
        "そうですね",
        "なるほど",
        "i see",
        "yeah",
        "uh",
        "um",
        "mhm",
        "ok",
        "okay",
        "right",
    }
)
_env_ws = os.environ.get("SCRIBE_TTS_ACK_WHITELIST")
if _env_ws:
    _TTS_ACK_WHITELIST = frozenset(t.strip().lower() for t in _env_ws.split(",") if t.strip())


# A single-flight container answers a concurrent (or still-running,
# client-canceled) request with HTTP 429. That is transient, so the worker
# backs off and retries the SAME segment a bounded number of times before
# giving up rather than dropping the utterance or counting it as a failure.
_TTS_BUSY_MAX_RETRIES = 4
_TTS_BUSY_BACKOFF_BASE_S = 0.2
_TTS_BUSY_BACKOFF_CAP_S = 1.0

# A synth timeout consumes the per-segment budget that queue wait already ate.
# When nothing fresher is queued, requeue the timed-out segment so the sole
# pending item is recovered and played late. Bounded so a genuinely wedged
# backend cannot loop forever.
_TTS_TIMEOUT_MAX_REQUEUE = 2

# Quarantine the replica (which flips ``available`` False and suppresses every
# enqueue) only after this many consecutive hard timeouts. A single heuristic
# timeout under queue-delay pressure must not silence the whole meeting.
_TTS_QUARANTINE_TIMEOUT_STREAK = 3


def _tts_queued() -> int:
    """Items waiting in the TTS queue (0 when the queue isn't built yet).

    Distinct from ``_tts_outstanding`` (which also counts the in-flight
    item): the lag gates must react to genuinely NEWER queued work, not to
    the segment currently being synthesized.
    """
    return state.tts_queue.qsize() if state.tts_queue else 0


def _text_matches_tts_target_language(text: str, target_lang: str) -> bool:
    """Fail closed on obvious translation-language mismatches.

    The room sink is audible to everyone, so a bad language route is worse than
    a dropped segment. This guard only handles script-separable cases; Latin
    same-script pairs still rely on the translator/ASR labels.
    """
    from meeting_scribe.backends.asr_filters import _detect_language_from_text

    target = _norm_lang(target_lang)
    script_lang = _detect_language_from_text(text)
    if script_lang == "unknown":
        return True
    if target == "en":
        return script_lang == "en"
    if target == "ja":
        # Kanji-only Japanese fragments look like zh to the script heuristic.
        return script_lang in {"ja", "zh"}
    if target == "zh":
        return script_lang == "zh"
    if target == "ko":
        return script_lang == "ko"
    if target in {"ru", "uk"}:
        return script_lang == "ru"
    if target in {"ar", "th", "hi"}:
        return script_lang == target
    return True


def _is_tts_translator_meta_response(text: str) -> bool:
    """Detect translator refusal/apology text that must never be spoken."""
    normalized = " ".join((text or "").strip().lower().split())
    if not normalized:
        return False

    meta_prefixes = (
        "i'm sorry",
        "i am sorry",
        "sorry,",
        "as an ai",
        "i can't",
        "i cannot",
        "the input",
        "the provided input",
        "it appears",
    )
    if normalized.startswith(meta_prefixes):
        return True

    if "does not appear" in normalized and (
        "meaningful" in normalized or "translatable" in normalized or "translation" in normalized
    ):
        return True
    if "doesn't appear" in normalized and (
        "meaningful" in normalized or "translatable" in normalized or "translation" in normalized
    ):
        return True
    return "cannot translate" in normalized or "can't translate" in normalized


def _tts_outstanding() -> int:
    """Total outstanding TTS work: in-flight + queued.

    Used by the producer backlog gates AND the health evaluator. With
    the semaphore-first worker loop, workers parked on
    ``state.tts_backend_semaphore`` hold NO queue items, so
    ``state.tts_in_flight + qsize()`` is the complete outstanding count.
    [P1-1-i3 + i4]
    """
    return state.tts_in_flight + (state.tts_queue.qsize() if state.tts_queue else 0)


def _flush_queued_tts_after_timeout() -> int:
    """Drop queued TTS after a backend timeout to avoid stale cascades."""
    if state.tts_queue is None:
        return 0
    dropped = 0
    while True:
        try:
            state.tts_queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        else:
            state.tts_queue.task_done()
            dropped += 1
    if dropped:
        state.metrics.tts_dropped_recovery_flush += dropped
        logger.warning("TTS recovery flush: dropped %d queued segment(s) after timeout", dropped)
    return dropped


def _enqueue_tts(event, speaker_id: str, *, retry: int = 0) -> None:
    """Push a translation segment onto the FIFO TTS backlog.

    Applies three producer-side gates before enqueue:
      1. Missing-origin drop - event.utterance_end_at is None is a
         code bug (asr_vllm MUST populate it). Refuse the segment.
         [P1-2-i5]
      2. Whitelist filler - drop short acknowledgment tokens
         ("はい", "I see", ...) when there's real outstanding work,
         so one-word interjections don't block real content.
         [P2-2-i1]
      3. Stale-on-enqueue - if the deadline has less than MIN_SLACK
         left AND a genuinely NEWER item is already QUEUED, drop
         rather than compete for a worker slot. Gating on queued (not
         outstanding) work is the fix for the silence-after-in-flight
         bug: a stale arrival used to be dropped while the queue was
         empty and the sole in-flight synth was about to finish.
    ``retry`` > 0 marks a segment the worker is re-driving after its own
    synth timeout: its original budget is spent, so it gets a fresh
    deadline extension and is not counted again as a fresh submission.
    Otherwise the existing drop-oldest policy handles queue saturation.
    """
    if state.tts_queue is None:
        return

    # Gate 1 [P1-2-i5]: missing speech-end origin is a code bug. Refuse.
    if event.utterance_end_at is None:
        logger.warning(
            "TTS refuse seg=%s: utterance_end_at missing - asr_vllm "
            "did not populate it (bug: start_meeting must set "
            "audio_wall_at_start)",
            event.segment_id,
        )
        state.metrics.tts_dropped_missing_origin += 1
        return

    # Deadline anchored to when translation completed (upstream-aware),
    # not when the speaker stopped talking. utterance_end_at is
    # audio-time which doesn't account for ASR + translation latency
    # - those can consume 5-6s of a speech-end-based budget before
    # TTS even sees the segment. translation.completed_at is the
    # wall-clock moment upstream finished, giving TTS a clean budget
    # for synthesis + delivery only.
    tts_origin = (
        event.translation.completed_at
        if event.translation and event.translation.completed_at is not None
        else time.monotonic()
    )
    if retry > 0:
        # Recovered-after-timeout item: the completed_at-anchored budget is
        # already blown, so anchor a fresh extension off now. Late speech
        # beats silence and the GPU cost of the retry is about to be paid.
        deadline = time.monotonic() + _TTS_MAX_SPEECH_LAG_S
    else:
        deadline = tts_origin + _TTS_MAX_SPEECH_LAG_S
    outstanding = _tts_outstanding()

    # Gate 2 [P2-2-i1]: whitelist filler drop.
    text = (event.translation.text or "").strip().lower()
    if text in _TTS_ACK_WHITELIST and outstanding > 0:
        logger.info(
            "TTS skip ack seg=%s text=%r (outstanding=%d)",
            event.segment_id,
            text,
            outstanding,
        )
        state.metrics.tts_dropped_filler += 1
        return

    # Gate 3 [P1-2-i1]: stale-on-enqueue. Only drop when a genuinely newer
    # item is already QUEUED; an empty queue means this arrival is the next
    # thing to speak, so admit it even if its budget is tight.
    now = time.monotonic()
    remaining = deadline - now
    if remaining < _TTS_PRODUCER_MIN_SLACK_S and _tts_queued() > 0:
        logger.info(
            "TTS skip stale-on-enqueue seg=%s remaining=%.2fs (queued=%d)",
            event.segment_id,
            remaining,
            _tts_queued(),
        )
        state.metrics.tts_dropped_stale_producer += 1
        return

    # Drop-oldest-on-full preserves the "play recent content" invariant.
    while state.tts_queue.full():
        try:
            dropped = state.tts_queue.get_nowait()
            state.tts_queue.task_done()
            dropped_event = dropped[0]
            state.metrics.tts_dropped_queue_full += 1
            logger.warning(
                "TTS backlog full (%d) - dropping oldest seg=%s to make room for %s",
                state.TTS_QUEUE_MAXSIZE,
                getattr(dropped_event, "segment_id", "?"),
                event.segment_id,
            )
        except asyncio.QueueEmpty:
            break
    try:
        # Queue tuple shape: (event, speaker_id, deadline, queued_at, retry)
        state.tts_queue.put_nowait((event, speaker_id, deadline, now, retry))
        # A requeue is internal recovery, not a fresh producer admission, so
        # it does not inflate the submitted count against delivered.
        if retry == 0:
            state.metrics.tts_submitted += 1
    except asyncio.QueueFull:
        logger.warning("TTS enqueue failed despite make-room loop")


def _start_tts_worker() -> None:
    """Create the TTS queue, container semaphore, and worker pool. Idempotent.

    Spawns ``state.TTS_WORKER_COUNT`` parallel worker tasks that drain
    the same shared queue under a semaphore-first flow - each worker
    acquires ``state.tts_backend_semaphore`` BEFORE dequeuing, so at
    most ``state.TTS_CONTAINER_MAX_CONCURRENCY`` workers are ever
    committed to a segment at once. See ``_tts_worker_loop``.
    """
    if state.tts_queue is None:
        state.tts_queue = asyncio.Queue(maxsize=state.TTS_QUEUE_MAXSIZE)
    if state.tts_backend_semaphore is None:
        state.tts_backend_semaphore = asyncio.Semaphore(state.TTS_CONTAINER_MAX_CONCURRENCY)
    if state.tts_dispatch_gate is None:
        # Token queue shared with the speakerphone button-feedback path.
        # Translation workers acquire a token before each synthesize call;
        # feedback uses ``get_nowait()`` for a true atomic try-acquire and
        # drops if the gate is empty. The container-concurrency constant
        # is the same as the semaphore so the two primitives stay in sync
        # for systems that have N>1 (today N=1, so this is one token).
        state.tts_dispatch_gate = asyncio.Queue(
            maxsize=state.TTS_CONTAINER_MAX_CONCURRENCY,
        )
        for _ in range(state.TTS_CONTAINER_MAX_CONCURRENCY):
            state.tts_dispatch_gate.put_nowait(object())
    # Prune any dead workers so a restart re-spawns them
    state.tts_worker_tasks = [t for t in state.tts_worker_tasks if not t.done()]
    while len(state.tts_worker_tasks) < state.TTS_WORKER_COUNT:
        idx = len(state.tts_worker_tasks)
        state.tts_worker_tasks.append(
            asyncio.create_task(_tts_worker_loop(idx), name=f"tts-worker-{idx}")
        )
    logger.info(
        "TTS worker pool started (workers=%d, container_concurrency=%d, maxsize=%d)",
        len(state.tts_worker_tasks),
        state.TTS_CONTAINER_MAX_CONCURRENCY,
        state.TTS_QUEUE_MAXSIZE,
    )


async def _tts_worker_loop(worker_idx: int = 0) -> None:
    """Semaphore-first TTS worker [P1-1-i4].

    Acquires ``state.tts_backend_semaphore`` BEFORE dequeuing, so
    workers without the semaphore hold nothing - no queue item, no
    in-flight count, no metrics. With
    ``state.TTS_CONTAINER_MAX_CONCURRENCY=1`` only ONE worker is ever
    committed to a segment; the other N-1 are parked on the
    semaphore.
    """
    assert state.tts_queue is not None
    assert state.tts_backend_semaphore is not None
    while True:
        try:
            # 1. ACQUIRE CONTAINER SLOT FIRST - parks here until a slot is free.
            async with state.tts_backend_semaphore:
                # 2. Now dequeue exactly one item. Blocks here if empty.
                event, speaker_id, deadline, _queued_at, retry = await state.tts_queue.get()
                try:
                    # Guard: skip if no active meeting (ghost synthesis after stop).
                    if not state.current_meeting:
                        continue
                    # Guard: no listeners → skip synthesis entirely to save GPU.
                    if not state._audio_out_clients:
                        continue
                    # 3. Dequeue deadline check [P1-1-i1]. Only drop when
                    # fresher work is queued behind this item; a sole expired
                    # item is still the next thing to speak, so play it late
                    # rather than into silence.
                    if time.monotonic() > deadline and _tts_queued() > 0:
                        logger.warning(
                            "TTS drop stale-at-dequeue seg=%s over=%.2fs (queued=%d)",
                            event.segment_id,
                            time.monotonic() - deadline,
                            _tts_queued(),
                        )
                        state.metrics.tts_dropped_stale_worker += 1
                        continue
                    # 4. Run the synth (pre-synth budget check + synthesis
                    # + post-synth re-check + segment-level histograms
                    # all live inside _do_tts_synthesis).
                    await _do_tts_synthesis(event, speaker_id, deadline, retry)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning(
                        "TTS worker error on seg=%s: %s",
                        getattr(event, "segment_id", "?"),
                        e,
                    )
                finally:
                    try:
                        state.tts_queue.task_done()
                    except ValueError:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # Defensive: any unexpected error in the semaphore path
            # should not kill the worker task. Log and loop.
            logger.exception("TTS worker %d outer loop error: %s", worker_idx, e)


def _record_segment_lag(event, now: float) -> None:
    """Record segment-level lag histograms ONCE per segment [P1-5-i2].

    Called exactly once per successful synthesis from ``_do_tts_synthesis``,
    BEFORE fan-out to listeners. N listeners cannot inflate these
    histograms to N samples.
    """
    if event.utterance_end_at is not None:
        state.metrics.end_to_end_lag_ms.append((now - event.utterance_end_at) * 1000.0)
        if event.translation and event.translation.completed_at is not None:
            state.metrics.upstream_lag_ms.append(
                (event.translation.completed_at - event.utterance_end_at) * 1000.0
            )
    if event.translation and event.translation.completed_at is not None:
        state.metrics.tts_post_translation_lag_ms.append(
            (now - event.translation.completed_at) * 1000.0
        )


async def _do_tts_synthesis(event, speaker_id, deadline: float, retry: int = 0) -> None:
    """Inner TTS synthesis - runs under the container semaphore.

    Flow:
      1. Cap text to MAX_TTS_CHARS (sentence-boundary aware).
      2. Filter listeners by language → has_matching_listener. Voice mode
         is not part of this filter: studio is the only supported mode,
         so every matching listener gets the same one synthesis.
      3. Pre-synth budget check: drop only if a newer item is queued.
         [P1-2-i1]
      4. Size-aware + deadline-aware wait_for, with 429-busy backoff and
         a timeout requeue of the sole pending item. [P1-5-i1 + P1-1-i2]
      5. Post-synth deadline re-check: drop late audio only if newer work
         is queued. [P1-1-i2]
      6. Record segment-level histograms ONCE. [P1-5-i2]
      7. Fan out (transport metrics only). [P1-5-i2]

    ``retry`` is the timeout-requeue count carried on the queue tuple; it
    bounds how many times a single wedged segment re-drives itself.

    The caller (``_tts_worker_loop``) already holds
    ``state.tts_backend_semaphore``, so this function does not
    re-acquire it.
    """
    from meeting_scribe.translation.queue import (
        MULTI_TARGET_ENABLED as _MULTI_TARGET_ENABLED,
    )

    # Caller guarantees state.tts_backend is non-None by gating TTS
    # work on the global's presence at submit/worker-spawn time -
    # assert it here so mypy can narrow the optional and every
    # downstream `state.tts_backend.<method>` call typechecks.
    assert state.tts_backend is not None

    # Professionalism redaction at the spoken-output chokepoint: the room
    # speaker and listener audio must never voice a banned term, even though
    # the raw journal text is retained. This covers the TTS path that the
    # serializer-level sanitization never sees.
    from meeting_scribe import content_filter

    text = content_filter.redact_text(event.translation.text)
    if _is_tts_translator_meta_response(text):
        logger.warning(
            "TTS drop translator-meta seg=%s source_lang=%s target_lang=%s text=%r",
            event.segment_id,
            getattr(event, "language", ""),
            _norm_lang(event.translation.target_language),
            text[:160],
        )
        state.metrics.tts_dropped_translator_meta += 1
        return

    # Cap text to ~30 seconds of audio (~100 words ≈ 200 chars).
    MAX_TTS_CHARS = int(os.environ.get("SCRIBE_TTS_MAX_CHARS", "180"))
    if len(text) > MAX_TTS_CHARS:
        cut = text[:MAX_TTS_CHARS].rfind("。")
        if cut < 100:
            cut = text[:MAX_TTS_CHARS].rfind(". ")
        if cut < 100:
            cut = MAX_TTS_CHARS
        text = text[: cut + 1]
        logger.info(
            "TTS text truncated: %d → %d chars",
            len(event.translation.text),
            len(text),
        )

    target_lang = _norm_lang(event.translation.target_language)
    if not _text_matches_tts_target_language(text, target_lang):
        logger.warning(
            "TTS drop language-mismatch seg=%s source_lang=%s target_lang=%s text=%r",
            event.segment_id,
            getattr(event, "language", ""),
            target_lang,
            text[:80],
        )
        return

    has_matching_listener = False
    total_listeners = 0
    skipped_lang = 0
    for ws in state._audio_out_clients:
        pref = state._audio_out_prefs.get(ws)
        if not pref:
            continue
        if getattr(pref, "delivery_mode", "simultaneous") == "drop":
            continue
        total_listeners += 1
        pref_lang = _norm_lang(pref.preferred_language)
        if pref_lang and pref_lang != target_lang:
            skipped_lang += 1
            continue
        has_matching_listener = True

    if not has_matching_listener:
        logger.info(
            "TTS skip seg=%s: no matching listeners (target_lang=%s, "
            "listeners=%d, skipped_for_lang=%d)",
            event.segment_id,
            target_lang,
            total_listeners,
            skipped_lang,
        )
        return

    # Studio is the only supported voice mode: one fixed Qwen3-TTS speaker
    # per target language, rendered exactly once per segment regardless of
    # listener count or a stale in-memory pref.voice_mode. Cloned per-
    # speaker voices retired - see backends/tts_voices.py.
    for voice_mode in ("studio",):
        # Pre-synth budget check [P1-2-i1]. The queue + semaphore wait
        # may have eaten budget since the producer admitted this
        # event. Compute expected synth time from rolling P95
        # (fallback to 2 s).
        remaining = deadline - time.monotonic()
        # Cap the P95 estimate - one slow request shouldn't poison
        # all future pre-synth checks and cause a cascade of drops.
        p95_s = min(
            (state.metrics.tts_synth_ms_p95 or 0) / 1000.0,
            _TTS_SYNTH_TIMEOUT_BASE_S,
        )
        expected = max(state.TTS_EXPECTED_SYNTH_DEFAULT_S, p95_s)
        if remaining < expected and _tts_queued() > 0:
            logger.warning(
                "TTS drop pre-synth seg=%s mode=%s remaining=%.2fs expected=%.2fs queued=%d",
                event.segment_id,
                voice_mode,
                remaining,
                expected,
                _tts_queued(),
            )
            state.metrics.tts_dropped_pre_synth += 1
            return

        from meeting_scribe.backends.tts_voices import studio_voice_for

        studio_voice = studio_voice_for(target_lang)
        used_fallback = False
        logger.info(
            "TTS synthesize: seg=%s mode=%s speaker_id=%s fallback=%s "
            "source_lang=%s target_lang=%s studio_voice=%s chars=%d",
            event.segment_id,
            voice_mode,
            speaker_id,
            used_fallback,
            getattr(event, "language", ""),
            target_lang,
            studio_voice,
            len(text),
        )

        # Deadline-aware wait_for ceiling [P1-1-i2 + P1-5-i1]. A SOLE pending
        # item (empty queue) gets the full size budget: clamping it to the
        # queue-eaten remaining budget gave a delayed sole item ~0.2s and it
        # always timed out. With newer work queued, the deadline still wins.
        size_timeout = _TTS_SYNTH_TIMEOUT_BASE_S + _TTS_SYNTH_TIMEOUT_PER_CHAR_S * len(text)
        effective_timeout = (
            size_timeout if _tts_queued() == 0 else min(size_timeout, max(0.2, remaining))
        )

        state.tts_in_flight += 1
        state.tts_inflight_started[(event.segment_id, target_lang)] = time.monotonic()
        synth_start = time.monotonic()
        streamed_chunks: list[np.ndarray] = []
        first_chunk_ms: float | None = None
        try:
            # Studio only: voice_reference stays None so synthesize_stream
            # always uses the named studio speaker. Cloned per-speaker
            # voices retired - defense-in-depth against a stale/racing
            # "cloned" preference ever reaching the backend.
            voice_reference = None
            chosen_tts_url = None
            choose_url = getattr(state.tts_backend, "choose_url_for_request", None)
            if callable(choose_url):
                chosen_tts_url = choose_url()

            async def _run_stream():
                nonlocal first_chunk_ms
                # Stream FROM the backend (keeps the container's
                # generator busy and gives us a real TTFA metric),
                # but do NOT fan out to listeners mid-stream.
                # Every chunk boundary was producing an audible
                # click because each chunk was wrapped in its own
                # WAV/RIFF header and played as a separate
                # BufferSource on the client; consecutive buffers
                # rarely join at a zero-crossing. Accumulate here
                # and send ONE coherent WAV per segment below.
                # Latency cost: the listener hears each segment
                # ~synth_time later than the old behaviour, but
                # given the 3.5 s ASR buffer that's ~1 s additional
                # delay, which listeners tolerate far better than
                # constant clicking.
                synth_kwargs = {
                    "text": text,
                    "language": target_lang,
                    "voice_reference": voice_reference,
                    "studio_voice": studio_voice,
                }
                if callable(choose_url):
                    synth_kwargs["target_url"] = chosen_tts_url
                # Acquire a token from the shared dispatch gate that
                # serializes access to the TTS backend so concurrent
                # synths don't overlap. The token is released in the
                # ``finally`` below, even if synthesize_stream raises.
                if state.tts_dispatch_gate is None:
                    # Defensive: lifespan should have initialised this,
                    # but if a test path hasn't, fall through to the
                    # legacy semaphore-only flow.
                    gate_token = None
                else:
                    gate_token = await state.tts_dispatch_gate.get()
                try:
                    async for chunk in state.tts_backend.synthesize_stream(**synth_kwargs):
                        if len(chunk) == 0:
                            continue
                        if first_chunk_ms is None:
                            first_chunk_ms = (time.monotonic() - synth_start) * 1000.0
                        streamed_chunks.append(chunk)
                        # Cooperative yield between chunks: lets ASR /
                        # translation reclaim the loop during long synths.
                        # Loop-lag traces from 2026-05-08 09:08 showed this
                        # frame at 17.7 s; even a no-op sleep(0) breaks the
                        # back-to-back chunk hot loop.
                        await asyncio.sleep(0)
                finally:
                    if gate_token is not None and state.tts_dispatch_gate is not None:
                        state.tts_dispatch_gate.put_nowait(gate_token)

            # Busy-retry + timeout-requeue loop around the deadline-bounded
            # stream. A 429 busy reject means the single-flight container is
            # mid-request (often a prior client-canceled one): back off and
            # retry the SAME segment. A hard timeout requeues the sole pending
            # item so late speech beats silence.
            busy_retries = 0
            while True:
                streamed_chunks.clear()
                first_chunk_ms = None
                try:
                    await asyncio.wait_for(_run_stream(), timeout=effective_timeout)
                    break
                except TtsBackendBusy:
                    busy_retries += 1
                    if busy_retries > _TTS_BUSY_MAX_RETRIES:
                        logger.warning(
                            "TTS busy (429) gave up after %d retries seg=%s",
                            busy_retries - 1,
                            event.segment_id,
                        )
                        return
                    backoff = min(
                        _TTS_BUSY_BACKOFF_BASE_S * (2 ** (busy_retries - 1)),
                        _TTS_BUSY_BACKOFF_CAP_S,
                    )
                    logger.info(
                        "TTS busy (429) seg=%s: backoff %.2fs, retry same segment (%d/%d)",
                        event.segment_id,
                        backoff,
                        busy_retries,
                        _TTS_BUSY_MAX_RETRIES,
                    )
                    await asyncio.sleep(backoff)
                    continue
                except TimeoutError:
                    logger.warning(
                        "TTS stream TIMEOUT seg=%s url=%s chars=%d timeout=%.2fs waited=%.2fs",
                        event.segment_id,
                        chosen_tts_url or "?",
                        len(text),
                        effective_timeout,
                        time.monotonic() - synth_start,
                    )
                    state.metrics.tts_synth_timeouts += 1
                    # Quarantine (which flips ``available`` False and suppresses
                    # every enqueue) only after a sustained streak of hard
                    # timeouts. One heuristic timeout under queue-delay pressure
                    # must not silence the whole meeting.
                    state.tts_consecutive_timeouts += 1
                    if state.tts_consecutive_timeouts >= _TTS_QUARANTINE_TIMEOUT_STREAK:
                        mark_timeout = getattr(state.tts_backend, "mark_synthesis_timeout", None)
                        if callable(mark_timeout):
                            mark_timeout(chosen_tts_url, effective_timeout)
                    # Recover the SOLE pending item by requeuing it (played
                    # late); a genuinely newer queued item (qsize>0) supersedes
                    # the stale requeue. Bounded so a wedged backend can't loop.
                    if _tts_queued() == 0 and retry < _TTS_TIMEOUT_MAX_REQUEUE:
                        _enqueue_tts(event, speaker_id, retry=retry + 1)
                    return
            # A completed stream proves the backend is responding (even if it
            # delivered empty audio): clear the consecutive-timeout streak.
            state.tts_consecutive_timeouts = 0
        finally:
            state.tts_in_flight -= 1
            state.tts_inflight_started.pop((event.segment_id, target_lang), None)

        audio = (
            np.concatenate(streamed_chunks) if streamed_chunks else np.zeros(0, dtype=np.float32)
        )

        # Post-synth deadline re-check [P1-1-i2]. The GPU cost is already
        # paid, so only drop late audio when fresher work is queued behind
        # it; otherwise play it late rather than into silence.
        if time.monotonic() > deadline and _tts_queued() > 0:
            logger.warning(
                "TTS post-synth deadline blown seg=%s over=%.2fs queued=%d",
                event.segment_id,
                time.monotonic() - deadline,
                _tts_queued(),
            )
            state.metrics.tts_dropped_post_synth += 1
            return

        # Double-check meeting still active after synthesis.
        if not state.current_meeting:
            logger.info(
                "TTS post-synthesize: meeting stopped, dropping seg=%s",
                event.segment_id,
            )
            return

        if len(audio) == 0:
            logger.warning(
                "TTS synthesize returned empty audio: seg=%s mode=%s",
                event.segment_id,
                voice_mode,
            )
            continue

        # === Segment-level histograms (ONCE per segment, BEFORE fan-out) ===
        # [P1-5-i2]. This is the ONLY place lag metrics are recorded.
        synth_ms = (time.monotonic() - synth_start) * 1000.0
        state.metrics.tts_synth_ms.append(synth_ms)
        state.metrics.tts_synth_ms_p95 = _percentile(sorted(state.metrics.tts_synth_ms), 0.95)
        _record_segment_lag(event, time.monotonic())
        state.metrics.tts_delivered += 1
        state.metrics.last_delivery_at = time.monotonic()

        # Save TTS output to disk (for replay/download).
        if state.current_meeting:
            tts_dir = state.storage._meeting_dir(state.current_meeting.meeting_id) / "tts"
            tts_dir.mkdir(exist_ok=True)
            import soundfile as _sf

            # Multi-target fan-out writes
            # `{segment_id}.{target_lang}.wav` so two targets for the
            # same segment don't collide. Legacy path stays
            # `{segment_id}.wav` so replay/exports keep working.
            wav_name = (
                f"{event.segment_id}.{target_lang}.wav"
                if _MULTI_TARGET_ENABLED
                else f"{event.segment_id}.wav"
            )
            _sf.write(str(tts_dir / wav_name), audio, 24000)

        # Single-shot fan-out: one coherent WAV per segment, no chunk
        # joins on the client side. The per-chunk call that used to
        # live inside _run_stream was removed 2026-04-15 to kill click
        # artifacts - if this call ever goes missing the listener gets
        # nothing, so guard it with an explicit comment.
        if state._audio_out_clients:
            await _send_audio_to_listeners(audio, target_lang, voice_mode, event, speaker_id)

        logger.info(
            "TTS streamed: seg=%s mode=%s chunks=%d audio_samples=%d ttfa_ms=%.0f total_ms=%.0f",
            event.segment_id,
            voice_mode,
            len(streamed_chunks),
            len(audio),
            first_chunk_ms or 0.0,
            synth_ms,
        )
