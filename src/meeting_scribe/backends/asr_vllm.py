"""vLLM ASR backend - Qwen3-ASR via OpenAI-compatible endpoint.

Primary ASR backend. Sends audio buffers to a vLLM-served Qwen3-ASR
model via HTTP. Superior Japanese quality.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import re
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Literal

import httpx
import numpy as np

from meeting_scribe.runtime import state

# ── W6a - Recovery state machine ────────────────────────────────
#
# The 2026-04-30 ASR cascade exposed three coupled gaps:
#
# 1. Watchdog fired 40+ times with no escalation. Fixed in W6b.
# 2. Recovery, when it eventually happened (Docker auto-restart),
# lost ~30s of audio because the backend treated the in-flight
# request's failure as "no transcript for this segment, advance".
# Recording.pcm kept growing the whole time, but ASR never
# revisited that range. Fixed here.
# 3. Stale httpx requests can complete late, after the backend has
# already been recovered + replayed. Without a generation guard
# they emit duplicate / out-of-order transcripts. Fixed here
# via `_recovery_generation`.

_RecoveryState = Literal["NORMAL", "RECOVERY_PENDING", "REPLAYING"]


import soundfile as sf  # type: ignore[import-untyped]

from meeting_scribe.backends.asr_filters import (
    _detect_language_from_text,
    _is_hallucination,
    _is_low_value_english_fragment,
    _looks_like_romaji_japanese,
)
from meeting_scribe.backends.asr_recovery import (  # noqa: F401  (constants re-exported for tests)
    _MAX_UNRESOLVED_SUBMISSIONS,
    _REPLAY_DURATION_CAP_S,
    InflightSubmission,
    _is_retriable_asr_error,
    _RecoveryMixin,
)
from meeting_scribe.backends.asr_vllm_audio import _trim_quiet_edges
from meeting_scribe.backends.base import ASRBackend
from meeting_scribe.models import TranscriptEvent

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000
VAD_ENERGY_THRESHOLD = 0.005


class VllmASRBackend(_RecoveryMixin, ASRBackend):
    """Qwen3-ASR via vLLM OpenAI-compatible endpoint.

    Buffers 4s of audio, encodes as WAV, sends to vLLM for transcription.
    Uses the same hallucination filtering and language detection as
    the local Qwen3-ASR backend.
    """

    def __init__(
        self,
        base_url: str = "",
        # Live-meeting ASR finalization cadence. Changed 2026-04-15 from
        # 1.5s → 3.5s after observing three linked pathologies on the
        # 2026-04-15 ja/en meeting:
        # 1. Translation quality suffered because 1.5s of audio is
        # rarely a complete thought - the model got `'はい'`,
        # `'うん'`, `'あの'` fragments with no context.
        # 2. TTS request rate exceeded the 2-container × 1-slot pool
        # capacity; requests queued ~4s inside the container,
        # bursting past the 5s synth deadline → mass dropouts.
        # 3. Short segments straddled speaker-change boundaries in
        # the 16s diarization window, producing wrong/unstable
        # speaker attribution even though diarization itself was
        # fine. 3.5s segments align much better with the 4s
        # diarization flush cadence.
        # Latency cost: +2s to on-screen transcript and first-audio.
        # Override via SCRIBE_ASR_BUFFER_SECONDS if you need the old
        # behavior (e.g. for a demo that needs sub-2s response).
        buffer_seconds: float = float(os.environ.get("SCRIBE_ASR_BUFFER_SECONDS", "3.5")),
        languages: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._client: httpx.AsyncClient | None = None
        self._model: str | None = None
        # Set of 1 or 2 language codes for the meeting. Length 1 = monolingual
        # (prompt biases ASR toward that one language; no translation hint).
        self._language_pair: set[str] = set(languages) if languages else set()
        # Cache the prompt so we don't rebuild it on every chunk. Invalidated
        # when _language_pair is reassigned (start_meeting does this).
        self._cached_prompt_pair: frozenset[str] | None = None
        self._cached_prompt: str = ""

        # Per-meeting contextual biasing (Phase 1 of the JA↔EN
        # translation-quality plan). The glossary is a {source ASR
        # mistake → canonical spelling} map; the attendee roster is a
        # list of proper-noun names. Both are spliced into the live
        # ASR system prompt (chat transport only - see
        # `_build_system_prompt`). They're populated by
        # `set_glossary` / `set_attendees`, which are invoked from
        # `start_meeting` after the storage sidecars are loaded.
        self._glossary: dict[str, str] = {}
        self._attendees: list[str] = []
        # Opt-in Dell/storage correction profile (set by start_meeting /
        # reprocess via set_dell_profile). When active it biases the ASR prompt
        # with the canonical Dell vocab AND runs the post-ASR mishear correction.
        # Off by default, so non-Dell meetings match the pre-profile path.
        self._dell_profile_active: bool = False
        # Track the (sorted) glossary + attendee identity so the prompt
        # cache invalidates when either changes mid-meeting.
        self._cached_prompt_glossary_key: tuple[tuple[str, ...], tuple[str, ...]] | None = None

        # Rolling window of recent emitted segment languages. Used to
        # detect Qwen3-ASR hallucinations on short audio: a single short
        # segment in language X when the recent history is dominated by
        # language Y is overwhelmingly a model hallucination (Whisper
        # family will fall back to high-frequency Japanese filler phrases
        # like "お疲れ様" or "えっと…" on ambiguous English audio). Long
        # audio is left alone - that's a legitimate bilingual switch.
        self._recent_segment_languages: deque[str] = deque(maxlen=8)

        # Per-speaker language history (v3b). When per-speaker sticky language is
        # enabled AND a speaker-timeline lookup is injected, the language hint is
        # keyed by the diarized speaker active in the buffer's time range instead
        # of the meeting-global rolling window, so an EN->JA speaker change does
        # not carry the previous speaker's pin across the boundary. Production
        # leaves the timeline unset (live diarization is not resolved at ASR
        # time), so this stays inert and the global path is used unchanged. The
        # eval-suite injects an oracle timeline from the diarized journal.
        self._sticky_perspeaker = os.environ.get("SCRIBE_LANG_STICKY_PERSPEAKER", "0") == "1"
        self._speaker_for_range: Callable[[int, int], int | None] | None = None
        self._per_speaker_languages: dict[int, deque[str]] = {}

        self._buffer: list[np.ndarray] = []
        self._buffer_samples = 0
        self._buffer_seconds = buffer_seconds  # kept so flush() restores the CONFIGURED threshold
        self._buffer_threshold = int(buffer_seconds * SAMPLE_RATE)

        # Segmentation policy. ``fixed`` (default) finalizes the buffer purely on
        # the _buffer_threshold sample count - the long-standing production
        # behavior. ``vad`` finalizes on a trailing pause (clause/sentence
        # boundary) once a minimum of audio has accumulated, with a hard sample
        # cap so latency stays bounded. Selected at construction from
        # SCRIBE_ASR_SEGMENTER so it is fixed for the life of a backend (and so
        # the eval-suite can A/B it via a restart, not a live poke).
        self._segmenter = os.environ.get("SCRIBE_ASR_SEGMENTER", "fixed").strip().lower()
        if self._segmenter not in ("fixed", "vad"):
            self._segmenter = "fixed"
        # VAD knobs, only consulted when _segmenter == "vad". A trailing window of
        # >= _vad_pause_samples below _vad_silence_rms after >= _vad_min_samples of
        # buffered audio is treated as a natural boundary; _vad_max_samples is the
        # hard latency cap that forces a flush even mid-utterance.
        self._vad_pause_samples = int(
            float(os.environ.get("SCRIBE_ASR_VAD_PAUSE_MS", "300")) / 1000.0 * SAMPLE_RATE
        )
        self._vad_min_samples = int(
            float(os.environ.get("SCRIBE_ASR_VAD_MIN_MS", "1200")) / 1000.0 * SAMPLE_RATE
        )
        self._vad_max_samples = int(
            float(os.environ.get("SCRIBE_ASR_VAD_MAX_MS", "6000")) / 1000.0 * SAMPLE_RATE
        )
        self._vad_silence_rms = float(os.environ.get("SCRIBE_ASR_VAD_SILENCE_RMS", "0.004"))
        self._segment_id: str | None = None
        self._revision = 0
        # Absolute sample offset (in the meeting's audio file) of the
        # FIRST sample currently sitting in the buffer. Set by the caller
        # on every process_audio_bytes call - the audio file is the
        # source of truth for timestamps, NOT an internal counter, so
        # server restart / meeting resume can't desync the transcript
        # from the audio it belongs to.
        self._buffer_start_sample: int = 0
        # Back-compat: old callers may still read _base_offset. Keep as
        # a mirror of the last-seen buffer-start sample. The backend no
        # longer USES it to stamp events.
        self._base_offset = 0
        self._on_event: Callable[[TranscriptEvent], Awaitable[None]] | None = None
        self.last_audio_chunk: np.ndarray | None = None
        self.last_final_monotonic: float | None = None
        self.last_real_speech_observed_monotonic: float | None = None
        # _last_response_time is None until the FIRST successful response.
        # This prevents the watchdog from firing on the first chunk of a new
        # meeting just because the server has been idle between meetings.
        self._last_response_time: float | None = None
        self._watchdog_timeout: float = 10.0  # seconds
        # Minimum buffer before the watchdog may flush - guards against
        # flushing tiny ~4000-sample chunks that ASR can't reliably transcribe
        self._min_watchdog_samples: int = int(0.8 * SAMPLE_RATE)  # 0.8s
        # Monotonic wall-clock ts at meeting start. Set by the caller when a
        # new meeting starts (server.py start_meeting). Used to compute
        # event.utterance_end_at is audio_wall_at_start + end_ms/1000, the
        # authoritative origin for the TTS speech-end SLA. When None, the
        # backend raises on event emission rather than silently using a wrong
        # origin - [P1-2-i5] strict policy.
        self.audio_wall_at_start: float | None = None

        # ── W6a - Recovery state machine ────────────────────────
        # Per-submission offset tracking + recovery-generation epoch.
        # See module docstring for the design rationale; W6b drives
        # state transitions via `_begin_recovery_pending()` and the
        # supervisor task in `runtime/recovery_supervisor.py`.
        self._submissions: list[InflightSubmission] = []
        self._next_request_id: int = 0
        self._recovery_state: _RecoveryState = "NORMAL"
        self._recovery_start_offset: int | None = None
        self._recovery_generation: int = 0
        # Asyncio event the supervisor awaits; set by _begin_recovery_pending.
        self._recovery_requested: asyncio.Event = asyncio.Event()
        self._inflight_tasks: set[asyncio.Task] = set()

        # ── W6b - Watchdog escalation counter ───────────────────
        # Increments on every watchdog fire (the dashboard tile shows
        # fires from the FIRST fire - see W5 watchdog_fires_total
        # contract). On reaching 3 consecutive fires (~30s of inference
        # hang), calls _begin_recovery_pending() to enter
        # RECOVERY_PENDING and signal the background supervisor.
        # Reset to 0 on every successful response.
        self._watchdog_consecutive_fires: int = 0
        # Threshold for transition. Configurable so tests can drive
        # the path with a smaller value, but prod stays at 3.
        self._watchdog_escalation_threshold: int = 3
        self._async_live_submit: bool = os.environ.get("SCRIBE_ASR_ASYNC_LIVE_SUBMIT", "1") != "0"

    def _repair_audio_wall_at_start(self, end_ms: int) -> None:
        """Recover the meeting clock if lifecycle restart state lost it.

        `start_meeting` is still the normal source of truth. This guard covers
        the live recovery case seen on the GB10 where the ASR backend kept
        emitting while its `audio_wall_at_start` field was reset to `None`.
        """
        if self.audio_wall_at_start is not None:
            return
        if state.current_meeting is not None and state.metrics.meeting_start > 0:
            self.audio_wall_at_start = state.metrics.meeting_start
            logger.warning(
                "ASR repaired missing audio_wall_at_start from active meeting: "
                "meeting_id=%s meeting_start=%.3f",
                getattr(state.current_meeting, "meeting_id", "?"),
                self.audio_wall_at_start,
            )
            return
        if state.current_meeting is not None:
            self.audio_wall_at_start = time.monotonic() - end_ms / 1000.0
            logger.warning(
                "ASR approximated missing audio_wall_at_start from current "
                "buffer end: meeting_id=%s end_ms=%s",
                getattr(state.current_meeting, "meeting_id", "?"),
                end_ms,
            )

    def set_event_callback(self, fn: Callable[[TranscriptEvent], Awaitable[None]]) -> None:
        self._on_event = fn

    def set_speaker_timeline(self, fn: Callable[[int, int], int | None] | None) -> None:
        """Inject a ``(start_ms, end_ms) -> cluster_id | None`` lookup for the
        per-speaker sticky-language path (v3b). Only consulted when
        ``SCRIBE_LANG_STICKY_PERSPEAKER=1``; production never sets this, so the
        global rolling-history hint is used unchanged."""
        self._speaker_for_range = fn

    def _language_hint_history(self, start_ms: int, end_ms: int) -> list[str]:
        """The language history to feed ``pick_language_hint`` for this buffer.

        Per-speaker (v3b) when sticky is on AND a speaker is resolved for the
        buffer's time range: returns that speaker's own rolling history (which
        may be empty for a speaker's first segment, so the hint correctly does
        not pin across a speaker change). Falls back to the meeting-global
        window when sticky is off or no speaker is resolved."""
        if self._sticky_perspeaker and self._speaker_for_range is not None:
            cid = self._speaker_for_range(start_ms, end_ms)
            if cid is not None:
                return list(self._per_speaker_languages.get(cid, ()))
        return list(self._recent_segment_languages)

    def _tail_rms(self, n_samples: int) -> float:
        """RMS of the trailing ``n_samples`` of the live buffer (pause detection).

        Walks the buffer list from the end so a multi-second buffer is not
        re-concatenated in full on every 20 ms chunk. Returns a loud sentinel
        (1.0) when there is no audio yet, so an empty tail never reads as a pause.
        """
        if n_samples <= 0 or not self._buffer:
            return 1.0
        collected: list[np.ndarray] = []
        total = 0
        for arr in reversed(self._buffer):
            collected.append(arr)
            total += len(arr)
            if total >= n_samples:
                break
        tail = np.concatenate(list(reversed(collected)))[-n_samples:]
        if len(tail) == 0:
            return 1.0
        return float(np.sqrt(np.mean(tail**2)))

    def _vad_boundary_reached(self) -> bool:
        """True when pause-aware segmentation should finalize the buffer.

        Flush on the hard latency cap, or once at least _vad_min_samples of audio
        have accumulated AND the trailing window is quiet (a clause/sentence
        pause). Below the minimum we never flush on a pause: that is what keeps a
        single hesitation from shattering one sentence into fragments.
        """
        if self._buffer_samples >= self._vad_max_samples:
            return True
        if self._buffer_samples < self._vad_min_samples:
            return False
        return self._tail_rms(self._vad_pause_samples) < self._vad_silence_rms

    def _segment_boundary_reached(self, watchdog_triggered: bool) -> bool:
        """Decide whether the current buffer should be finalized this chunk.

        ``fixed`` mode keeps the long-standing sample-count threshold; ``vad``
        mode defers to :meth:`_vad_boundary_reached`. The watchdog and the
        flush() sentinel (_buffer_threshold forced to 0) always finalize so the
        end-of-meeting tail and the stall recovery path behave the same under
        both segmenters.
        """
        if watchdog_triggered or self._buffer_threshold == 0:
            return True
        if self._segmenter == "vad":
            return self._vad_boundary_reached()
        return self._buffer_samples >= self._buffer_threshold

    def _build_system_prompt(self) -> str:
        """Build the ASR system prompt with the meeting's expected
        languages + optional contextual biasing (glossary + attendees).

        Without naming the languages explicitly Qwen3-ASR over-confidently
        labels Germanic-family speech (Dutch, German, sometimes Norwegian)
        as English. Spelling out the exact pair gives it a strong prior.

        Phase 1 of the JA↔EN translation-quality plan: when a per-
        meeting glossary or attendee roster is loaded, splice it onto
        the prompt as a "Key terms / Attendees" suffix. Qwen3-ASR's
        model card explicitly supports contextual biasing via the
        system prompt; we use the chat transport (default -
        `SCRIBE_ASR_TRANSPORT=chat`) so the system message is forwarded
        to the model verbatim. The transcriptions transport rejects
        multi-line `prompt`, so we deliberately omit biasing there.
        """
        pair = frozenset(self._language_pair)
        glossary_key = (
            tuple(sorted(self._glossary.keys())),
            tuple(sorted(self._attendees)),
            self._dell_profile_active,
        )
        if (
            pair == self._cached_prompt_pair
            and glossary_key == self._cached_prompt_glossary_key
            and self._cached_prompt
        ):
            return self._cached_prompt

        from meeting_scribe.languages import LANGUAGE_REGISTRY

        if not pair:
            prompt = "Transcribe the audio in the original spoken language. Do not translate."
        else:
            # Map each ISO code to its English name (e.g. "nl" → "Dutch").
            # Falls back to upper-cased code if the language registry
            # doesn't have it.
            names: list[str] = []
            for code in sorted(pair):
                lang = LANGUAGE_REGISTRY.get(code)
                if lang is not None:
                    names.append(f"{lang.name} ({code})")
                else:
                    names.append(code.upper())
            joined = " or ".join(names) if len(names) <= 2 else ", ".join(names)
            prompt = (
                f"Transcribe the audio in the original spoken language. "
                f"The speaker is using {joined}. "
                f"Do NOT translate. If the speech is in one of these "
                f"languages, output it verbatim in that language."
            )
            if pair == {"en", "ja"}:
                prompt += (
                    " For English/Japanese meetings, output English only when "
                    "the spoken audio is unmistakably English; do not infer "
                    "English words from Japanese speech or from silence."
                )

        # Glossary + attendees suffix. Sorted for stable cache keys. When the
        # Dell profile is active the bundled canonical vocab rides along in the
        # same "Key terms" clause (the post-ASR correction is the backstop).
        bias_terms = set(self._glossary.keys())
        if self._dell_profile_active:
            from meeting_scribe import dell_corrections

            bias_terms |= set(dell_corrections.dell_vocab())
        if bias_terms:
            keys = ", ".join(sorted(bias_terms))
            prompt += (
                f" Key terms used in this meeting: {keys}. "
                f"Spell these terms exactly as written when transcribing."
            )
        if self._attendees:
            names_joined = ", ".join(sorted(self._attendees))
            prompt += (
                f" Attendees / proper names: {names_joined}. Spell these names exactly as written."
            )

        self._cached_prompt = prompt
        self._cached_prompt_pair = pair
        self._cached_prompt_glossary_key = glossary_key
        return self._cached_prompt

    def set_languages(self, languages: list[str] | tuple[str, ...]) -> None:
        """Update the meeting's languages (1 = monolingual, 2 = bilingual pair)
        and invalidate the prompt cache.
        """
        self._language_pair = set(languages)
        self._cached_prompt_pair = None
        self._cached_prompt = ""
        self._recent_segment_languages.clear()

    def set_glossary(self, glossary: dict[str, str]) -> None:
        """Update the per-meeting glossary used for ASR contextual
        biasing. Called by start_meeting after loading the sidecar.
        Idempotent + invalidates the prompt cache."""
        self._glossary = {str(k): str(v) for k, v in (glossary or {}).items()}
        self._cached_prompt_glossary_key = None
        self._cached_prompt = ""

    def set_attendees(self, attendees: list[str] | tuple[str, ...]) -> None:
        """Update the per-meeting attendee roster used for ASR
        contextual biasing. Idempotent + invalidates the prompt cache."""
        self._attendees = [str(a) for a in (attendees or [])]
        self._cached_prompt_glossary_key = None
        self._cached_prompt = ""

    def set_dell_profile(self, active: bool) -> None:
        """Toggle the opt-in Dell profile (ASR vocab biasing + post-ASR
        correction). Idempotent; invalidates the prompt cache on change."""
        active = bool(active)
        if active == self._dell_profile_active:
            return
        self._dell_profile_active = active
        self._cached_prompt_glossary_key = None
        self._cached_prompt = ""

    async def start(self) -> None:
        """Connect to vLLM endpoint and detect model."""
        self._client = httpx.AsyncClient(base_url=self._base_url, timeout=30.0)
        # Reset watchdog state on every start - this prevents the watchdog from
        # firing on the first chunk of a new meeting when the backend has been
        # idle between meetings.
        self._last_response_time = None
        self._buffer.clear()
        self._buffer_samples = 0
        self._segment_id = None
        self._revision = 0

        # Health check
        resp = await self._client.get("/health")
        resp.raise_for_status()

        # Auto-detect model
        resp = await self._client.get("/v1/models")
        resp.raise_for_status()
        models = resp.json().get("data", [])
        if models:
            self._model = models[0]["id"]
        else:
            msg = "No models available at vLLM ASR endpoint"
            raise RuntimeError(msg)

        logger.info("vLLM ASR connected: model=%s", self._model)

    async def stop(self) -> None:
        """Release HTTP client."""
        if self._client:
            await self._client.aclose()
            self._client = None
        self._buffer.clear()
        self._buffer_samples = 0
        self._last_response_time = None  # so next meeting starts clean

    async def process_audio(
        self,
        audio: np.ndarray,
        sample_offset: int,
        sample_rate: int = 16000,
        *,
        _is_replay: bool = False,
    ) -> AsyncIterator[TranscriptEvent]:
        """Buffer audio and transcribe when threshold is reached.

        ``sample_offset`` is the absolute sample index of the FIRST
        sample in ``audio`` within the meeting's audio file. Events
        emitted from this call are stamped with (start, end) derived
        from the first sample of the buffer, not an internal counter.

        ``_is_replay`` is set by W6a's `replay_until_caught_up` so
        replay submissions bypass the live-suppression check during
        RECOVERY_PENDING / REPLAYING. Live audio still goes to
        recording.pcm via the unrelated audio_writer path; replay
        re-reads from there and feeds it through the recovered backend.
        """
        if self._client is None:
            return

        # ── W6a - Live suppression during recovery ─────────────
        # During RECOVERY_PENDING / REPLAYING, the inference endpoint
        # is presumed wedged or being recreated. Live audio chunks
        # still arrive via WS and still get appended to recording.pcm
        # (independent path), so the audio is preserved on disk.
        # Submitting them to the wedged endpoint would just generate
        # more failed submissions and pollute the deque. Reset the
        # in-memory chunk buffer and return early.
        if not _is_replay and self._recovery_state in ("RECOVERY_PENDING", "REPLAYING"):
            self._buffer.clear()
            self._buffer_samples = 0
            if self._segment_id is not None and self._revision > 0:
                self._segment_id = None
                self._revision = 0
            return

        if self._segment_id is None:
            self._segment_id = str(uuid.uuid4())
            self._revision = 0

        # First append to an empty buffer anchors the buffer's start
        # sample to where THIS chunk lives in the audio file.
        if self._buffer_samples == 0:
            self._buffer_start_sample = sample_offset
            self._base_offset = sample_offset  # back-compat mirror

        self._buffer.append(audio)
        self._buffer_samples += len(audio)

        # Watchdog: force flush if no ASR response within timeout AND we have
        # enough buffered audio for ASR to produce meaningful output.
        # Guards against:
        # - Firing on the first chunk of a new meeting (last_response_time is None)
        # - Flushing tiny ~4000-sample chunks that ASR can't reliably transcribe
        watchdog_triggered = (
            self._last_response_time is not None
            and self._buffer_samples >= self._min_watchdog_samples
            and self._buffer_samples < self._buffer_threshold
            and time.monotonic() - self._last_response_time > self._watchdog_timeout
        )
        if self._segment_boundary_reached(watchdog_triggered):
            combined = np.concatenate(self._buffer)
            rms = float(np.sqrt(np.mean(combined**2)))

            if rms < VAD_ENERGY_THRESHOLD:
                if watchdog_triggered:
                    logger.debug(
                        "ASR watchdog ignored sub-VAD buffer: rms=%.4f < %.4f (%d samples)",
                        rms,
                        VAD_ENERGY_THRESHOLD,
                        self._buffer_samples,
                    )
                    self._watchdog_consecutive_fires = 0
                    self._last_response_time = time.monotonic()
                self._buffer.clear()
                self._buffer_samples = 0
                if self._segment_id and self._revision > 0:
                    self._segment_id = None
                    self._revision = 0
                return

            if watchdog_triggered:
                logger.warning(
                    "ASR watchdog: no response in %.0fs, forcing flush (%d samples)",
                    self._watchdog_timeout,
                    self._buffer_samples,
                )
                # ── W6b - Count + escalate ───────────────────────────
                # Only count watchdog fires for buffers that pass VAD and
                # will actually be submitted. Low-level room noise should
                # not drive recovery with an empty submission deque.
                self._watchdog_consecutive_fires += 1
                try:
                    state.metrics.watchdog_fires_total += 1
                    state.metrics._watchdog_fire_timestamps.append(time.monotonic())
                except AttributeError:
                    pass  # metrics not yet wired (warmup); harmless

                if self._watchdog_consecutive_fires >= self._watchdog_escalation_threshold:
                    self._begin_recovery_pending()

            buffer_start_sample = self._buffer_start_sample
            segment_id = self._segment_id
            self._segment_id = str(uuid.uuid4())
            self._revision = 0
            self._buffer.clear()
            self._buffer_samples = 0
            # Next buffer starts where this one ended. The caller can
            # override by passing a fresh sample_offset on the next
            # process_audio_bytes call (e.g. after a mic gap).
            self._buffer_start_sample += len(combined)
            self._base_offset = self._buffer_start_sample

            if (
                self._async_live_submit
                and self._on_event
                and not _is_replay
                and state.current_meeting is not None
                and state.audio_writer is not None
            ):
                task = asyncio.create_task(
                    self._submit_combined_audio(combined, buffer_start_sample, segment_id),
                    name=f"asr-submit-{segment_id}",
                )
                self._inflight_tasks.add(task)
                task.add_done_callback(self._on_submit_task_done)
                return

            event = await self._submit_combined_audio(combined, buffer_start_sample, segment_id)
            if event is not None:
                yield event

    async def _submit_combined_audio(
        self,
        combined: np.ndarray,
        buffer_start_sample: int,
        segment_id: str,
    ) -> TranscriptEvent | None:
        combined, trim_start_samples = _trim_quiet_edges(combined)
        asr_start_sample = buffer_start_sample + trim_start_samples

        wav_buf = io.BytesIO()
        sf.write(wav_buf, combined, SAMPLE_RATE, format="WAV")
        wav_bytes = wav_buf.getvalue()
        audio_b64 = base64.b64encode(wav_bytes).decode()

        _rtt_t0 = time.monotonic()
        _audio_start_offset = asr_start_sample * 2
        _audio_end_offset = _audio_start_offset + len(combined) * 2
        _submission = self._track_submission_start(_audio_start_offset, _audio_end_offset)
        try:
            from meeting_scribe.asr_request import pick_language_hint

            system_prompt = self._build_system_prompt()
            # Transport selection. SCRIBE_ASR_TRANSPORT=transcriptions
            # is the Phase 2 opt-in path that routes via vLLM's
            # /v1/audio/transcriptions endpoint so the `language` hint
            # can be baked into the assistant prefix server-side.
            # Default ``chat`` matches long-standing production
            # behavior (no language pinning).
            transport = os.environ.get("SCRIBE_ASR_TRANSPORT", "chat")
            if transport not in ("chat", "transcriptions"):
                transport = "chat"
            # Rolling-history language hint - only meaningful for the
            # transcriptions transport. The chat path silently ignores
            # `language`, so this is wasted work there. Always None on
            # chat keeps the request body minimal + matches the existing
            # test expectations.
            language_hint = None
            if transport == "transcriptions":
                _start_ms = int(asr_start_sample / SAMPLE_RATE * 1000)
                _end_ms = _start_ms + int(len(combined) / SAMPLE_RATE * 1000)
                language_hint = pick_language_hint(
                    self._language_hint_history(_start_ms, _end_ms),
                    sorted(self._language_pair),
                )
            base = str(self._client.base_url).rstrip("/")
            # The POST runs under authoritative GPU admission (A0c) with one
            # bounded in-place retry on a retriable 5xx / transport fault, so a
            # transient failure is absorbed here rather than dropped. During
            # recording the holder already opened a coarse session, so admission
            # is a re-entrant no-op; a dev sidecar transcription is aborted on a
            # prod reservation. See ``_transcribe_with_retry``.
            text, lang = await self._transcribe_with_retry(
                base=base,
                audio_b64=audio_b64,
                system_prompt=system_prompt,
                transport=transport,
                language_hint=language_hint,
            )
            if not self._track_submission_complete(_submission):
                return None
            self._watchdog_consecutive_fires = 0
            # Stamp the watchdog clock ONLY on a genuine successful response.
            # The failure path below deliberately leaves it stale so the
            # watchdog stays a live backstop during a fast-5xx burst (a
            # response that survives to here is real, even if filtered to "").
            self._last_response_time = time.monotonic()
            try:
                state.metrics.asr_request_rtt_ms.append((time.monotonic() - _rtt_t0) * 1000)
            except AttributeError:
                pass  # metrics field missing in some test stubs - observability only, never blocks ASR

            if text and self._language_pair:
                script_lang = _detect_language_from_text(text)
                # Script-based detection trusts the WRITTEN form over Qwen3-ASR's
                # own language tag. Two outcomes matter:
                #
                # 1. ``script_lang`` is a member of the meeting pair, but
                # differs from the ASR tag → relabel. (Common: Qwen3
                # confidently tags Dutch/Spanish as English.)
                # 2. ``script_lang`` is OUTSIDE the meeting pair → drop the
                # segment outright. (Observed 2026-05-15 live meeting:
                # Chinese script "电视啊，这样，这样。" arriving with
                # ``language=ja`` and surviving the pair-membership check
                # below because the ASR tag was in-pair. The script
                # itself is the giveaway - it can't be both Chinese and
                # Japanese; trust the bytes on the wire.)
                if (
                    script_lang
                    and script_lang != "unknown"
                    and script_lang not in self._language_pair
                ):
                    logger.info(
                        "Dropping ASR segment - script detected %s outside meeting pair %s: %r",
                        script_lang,
                        sorted(self._language_pair),
                        text[:80],
                    )
                    text = ""
                else:
                    if script_lang in self._language_pair and script_lang != lang:
                        logger.info(
                            "ASR script corrected tag: %r → %r on %r",
                            lang,
                            script_lang,
                            text[:80],
                        )
                        lang = script_lang
                    try:
                        from meeting_scribe.language_correction import correct_segment_language

                        corrected = correct_segment_language(text, lang, self._language_pair)
                        if corrected != lang:
                            lang = corrected
                    except Exception:
                        logger.debug("lingua post-correction failed", exc_info=True)

            if self._language_pair and lang not in self._language_pair:
                logger.debug(
                    "Dropping %s segment (meeting pair: %s): '%s'",
                    lang,
                    self._language_pair,
                    text[:40] if text else "",
                )
                text = ""
            if (
                text
                and self._language_pair == {"en", "ja"}
                and lang == "en"
                and _is_low_value_english_fragment(text)
            ):
                logger.debug("Dropping low-value English ASR fragment: '%s'", text[:40])
                text = ""

            # Romaji-Japanese ASR-leak guard. Qwen3-ASR sometimes tags
            # Japanese audio as English and emits a Hepburn transliteration
            # (e.g. ``Speedo, kai sen gata ni tsuite wa marukawa.``). The
            # existing script-based pair check classifies this as Latin
            # → ``en`` so it survives every guard above. On by default after the
            # eval-suite confirmed the promotion: on the alternating-interpreter
            # town hall it cut cross-language hallucinations from 8 to 2 segments
            # and language misdetections to 0 (reproduced across two independent
            # runs), and on a cleaner en/ja meeting it dropped nothing legitimate
            # (segment count unchanged). Set ``SCRIBE_ROMAJI_GUARD=shadow`` to log
            # would-drop hits without acting, or ``off`` to disable.
            if text and self._language_pair == {"en", "ja"} and lang == "en":
                _romaji_hit, _romaji_reason = _looks_like_romaji_japanese(text)
                if _romaji_hit:
                    _mode = os.environ.get("SCRIBE_ROMAJI_GUARD", "on").lower()
                    if _mode == "on":
                        logger.info(
                            "Dropping romaji-Japanese ASR leak (%s): %r",
                            _romaji_reason,
                            text[:80],
                        )
                        text = ""
                    elif _mode == "shadow":
                        logger.info(
                            "SHADOW romaji-Japanese (%s, would drop): %r",
                            _romaji_reason,
                            text[:80],
                        )

            # Hangul-in-JA guard. The script check tags any segment with
            # kana > 0 and CJK ratio > 0.3 as ``ja`` - Korean text can
            # piggyback when a kana lifter is present (e.g.
            # ``Ah, 운영 회사 니 쪽에 집어 넣まれ TIS.``). Sum Hangul across
            # the whole segment so several short runs separated by spaces
            # and kana still trip the threshold.
            if text and self._language_pair == {"en", "ja"} and lang == "ja":
                _hangul_total = len(re.findall(r"[가-힯]", text))
                if _hangul_total >= 4:
                    logger.info(
                        "Dropping Hangul-in-JA segment (hangul=%d): %r",
                        _hangul_total,
                        text[:80],
                    )
                    text = ""

            # Short-audio language-flip hallucination guard. A model that
            # has been transcribing English steadily and then emits a
            # single short Japanese segment is almost certainly halluci-
            # nating high-frequency filler phrases. The pair-membership +
            # script-correction checks above can't see this - both letters
            # of the dialect-pair are legitimate, and the script genuinely
            # IS Japanese (just not what the speaker actually said). Look
            # at history instead.
            audio_duration_s = len(combined) / SAMPLE_RATE
            if (
                text
                and lang
                and lang in self._language_pair
                and audio_duration_s < 1.5
                and len(self._recent_segment_languages) >= 4
            ):
                recent = list(self._recent_segment_languages)
                dominant = max(set(recent), key=recent.count)
                dominant_count = recent.count(dominant)
                if dominant_count >= len(recent) * 0.75 and lang != dominant:
                    logger.info(
                        "Dropping short-audio language-flip hallucination: "
                        "%.2fs in %r against %d/%d recent %r segments: %r",
                        audio_duration_s,
                        lang,
                        dominant_count,
                        len(recent),
                        dominant,
                        text[:80],
                    )
                    text = ""
        except asyncio.CancelledError:
            raise
        except (httpx.HTTPError, KeyError, IndexError) as e:
            if not self._track_submission_failed(_submission, e):
                return None
            # A retriable fault that exhausted its retry budget means this audio
            # range never got a transcript. Route it into replay IMMEDIATELY
            # (idempotent, not gated on a fire-count threshold) so a lone failure
            # right before a pause or stop is still replayed once the backend
            # recovers, instead of being silently advanced past. The watchdog
            # clock is intentionally NOT stamped on this path, keeping it a
            # backstop. A 4xx / parse error is terminal too but replay cannot fix
            # it, so it is dropped without entering recovery.
            if _is_retriable_asr_error(e):
                logger.warning("vLLM ASR request failed after retries, entering recovery: %s", e)
                self._begin_recovery_pending()
            else:
                logger.warning("vLLM ASR request failed (non-retriable, dropped): %s", e)
            text = ""
            lang = "unknown"

        if text and (len(text) > 200 or _is_hallucination(text)):
            logger.debug("Filtered hallucination: '%s'", text[:40])
            text = ""

        # Opt-in Dell mishear correction on the finalized text, before it
        # becomes a TranscriptEvent (so journal + translation + UI all agree).
        if text and self._dell_profile_active:
            from meeting_scribe import dell_corrections

            text = dell_corrections.correct_text(text, active=True)

        # ``_last_response_time`` is stamped in the success branch above, never
        # here: a fast-5xx burst must leave the watchdog clock stale so recovery
        # is driven by the terminal-failure path, not reset on every failure.
        # Any ``text = ""`` above suppresses the event entirely - no journal
        # row, no event emitted to the translation queue, nothing in the UI.
        # All guard branches in this method use this idiom; do not journal
        # blank rows.
        if not text:
            return None

        self.last_audio_chunk = combined
        start_ms = int(asr_start_sample / SAMPLE_RATE * 1000)
        end_ms = start_ms + int(len(combined) / SAMPLE_RATE * 1000)

        if lang in self._language_pair:
            self._recent_segment_languages.append(lang)
            # Mirror into the per-speaker window (v3b) so the next buffer from the
            # same diarized speaker sees this speaker's own history, not the
            # meeting-global one. Inert unless a speaker timeline is injected.
            if self._sticky_perspeaker and self._speaker_for_range is not None:
                cid = self._speaker_for_range(start_ms, end_ms)
                if cid is not None:
                    self._per_speaker_languages.setdefault(
                        cid, deque(maxlen=self._recent_segment_languages.maxlen)
                    ).append(lang)

        utterance_end_at: float | None = None
        self._repair_audio_wall_at_start(end_ms)
        if self.audio_wall_at_start is not None:
            utterance_end_at = self.audio_wall_at_start + end_ms / 1000.0
        else:
            logger.warning(
                "ASR emit without audio_wall_at_start - utterance_end_at "
                "will be None and TTS will refuse this segment. This is a "
                "server init bug (start_meeting must set audio_wall_at_start)."
            )

        event = TranscriptEvent(
            segment_id=segment_id,
            revision=1,
            is_final=True,
            start_ms=start_ms,
            end_ms=end_ms,
            language=lang,
            text=text,
            utterance_end_at=utterance_end_at,
        )
        self.last_final_monotonic = time.monotonic()
        self.last_real_speech_observed_monotonic = self.last_final_monotonic

        if self._on_event:
            await self._on_event(event)
            return None
        return event

    async def _drain_inflight_tasks(self, *, timeout_s: float = 15.0) -> None:
        if not self._inflight_tasks:
            return
        pending = set(self._inflight_tasks)
        done, still_pending = await asyncio.wait(pending, timeout=timeout_s)
        for task in done:
            self._on_submit_task_done(task)
        if still_pending:
            logger.warning(
                "ASR drain timed out with %d live submission task(s) still pending",
                len(still_pending),
            )

    def _on_submit_task_done(self, task: asyncio.Task) -> None:
        self._inflight_tasks.discard(task)
        if task.cancelled():
            return
        try:
            task.result()
        except Exception:
            logger.exception("ASR live submission task failed")

    async def flush(self) -> AsyncIterator[TranscriptEvent]:
        """Flush buffered audio."""
        await self._drain_inflight_tasks()
        if self._buffer_samples >= SAMPLE_RATE // 2 and self._client:
            old_async_live_submit = self._async_live_submit
            self._async_live_submit = False
            self._buffer_threshold = 0
            try:
                async for event in self.process_audio(np.array([], dtype=np.float32), 0):
                    yield event
            finally:
                # Restore the CONFIGURED threshold, not a hardcoded 4.0s. The
                # backend is a long-lived singleton reused across meetings; the
                # old hardcode silently changed every later meeting's buffering
                # to 4.0s regardless of buffer_seconds.
                self._buffer_threshold = int(self._buffer_seconds * SAMPLE_RATE)
                self._async_live_submit = old_async_live_submit
        await self._drain_inflight_tasks()

    async def process_audio_bytes(
        self,
        pcm_s16le: bytes,
        sample_offset: int | None = None,
        *,
        _is_replay: bool = False,
    ) -> None:
        """Process raw s16le PCM bytes.

        ``sample_offset`` is the absolute sample index of the FIRST
        sample in ``pcm_s16le`` within the meeting's audio file. When
        None, the backend falls back to its running internal counter -
        but callers that own a meeting-wide audio file (the live
        server) MUST pass the real offset so transcript alignment
        survives server restarts and meeting resume.

        ``_is_replay`` is forwarded to ``process_audio`` so W6a's
        replay path bypasses the live-suppression check during
        RECOVERY_PENDING / REPLAYING.
        """
        audio = np.frombuffer(pcm_s16le, dtype=np.int16).astype(np.float32) / 32768.0
        if sample_offset is None:
            sample_offset = self._buffer_start_sample + self._buffer_samples
        async for _ in self.process_audio(audio, sample_offset, _is_replay=_is_replay):
            pass
