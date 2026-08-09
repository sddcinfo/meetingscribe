"""Isolated resumer for durable post-stop ASR back-fill obligations.

When a meeting is stopped (or the app restarted) while ASR is still unavailable,
``routes/meeting_stop_asr_gap`` records a durable obligation via
``runtime/asr_backfill`` instead of only logging the gap. This long-lived
supervisor parks on that store's event, waits until ASR is REALLY healthy (a
synthetic-inference probe, not ``/health``), then re-transcribes each unresolved
audio byte-range from the meeting's FROZEN ``recording.pcm`` and writes the
result straight into THAT meeting's journal.

Why this cannot reuse the live replay path (``asr_recovery.replay_until_caught_up``):
after stop, ``state.current_meeting`` is None or belongs to a NEWLY started
meeting, so an event routed through the live singleton
(``pipeline/transcript_event._process_event``) would be dropped or miswritten
into the next meeting, and meeting START resets the shared ASR buffers the live
replay depends on. This resumer is fully isolated: a fresh httpx client, a fresh
system prompt, a meeting-bound sink that appends directly to the stopped
meeting's journal via ``state.storage``, and a segment_id derived
deterministically from the audio byte-range. It never reads
``state.current_meeting`` and never touches the live backend's mutable state.

Exactly-once holds two ways: the obligation record is the primary ledger (a
range is discharged only after its ASR response is confirmed, then evicted), and
the deterministic segment_id lets the journal dedup collapse any duplicate a
mid-obligation restart could produce. Started in ``runtime.lifespan`` and
cancelled at shutdown.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time

import httpx

from meeting_scribe.asr_request import encode_pcm16_to_wav_b64, transcribe_audio_chunk
from meeting_scribe.backends.asr_recovery import _is_retriable_asr_error
from meeting_scribe.backends.model_detect import resolve_served_model
from meeting_scribe.models import TranscriptEvent
from meeting_scribe.runtime import asr_backfill, state
from meeting_scribe.runtime.synthetic_probe import asr_synthetic_probe

logger = logging.getLogger(__name__)

# Recording.pcm is s16le mono @ 16 kHz, so byte_offset / 2 = sample index.
_SAMPLE_RATE = 16000
_BYTES_PER_SAMPLE = 2

POLL_INTERVAL_S = 5.0
POLL_INTERVAL_MAX_S = 30.0
DEBOUNCE_S = 3.0
POST_RECOVERY_GRACE_S = 2.0
# Polite spacing between per-range transcribe POSTs so a large obligation stays
# low-priority on the shared GB10 GPU (probe/back-fill traffic must yield to any
# live meeting).
REPLAY_ITEM_SPACING_S = 0.1
_ASR_TIMEOUT_S = 30.0


async def asr_backfill_loop() -> None:
    """Long-lived resumer: wait for obligations, wait for ASR health, discharge.

    The first action is a disk scan (restart durability), then it parks on the
    obligations event and drains everything outstanding on each wake.
    """
    try:
        meetings_root = state.config.meetings_dir
        found = asr_backfill.scan_disk_for_obligations(meetings_root)
        if found:
            logger.info("asr_backfill: startup scan found outstanding obligations for %s", found)
            asr_backfill.obligations_event().set()
    except Exception:
        logger.exception("asr_backfill: startup disk scan failed (non-fatal)")

    while True:
        try:
            await asr_backfill.obligations_event().wait()
        except asyncio.CancelledError:
            raise

        try:
            if await _wait_until_asr_healthy():
                await asyncio.sleep(POST_RECOVERY_GRACE_S)
                await _discharge_all_obligations()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("asr_backfill: discharge cycle failed; re-arming")
        finally:
            asr_backfill.obligations_event().clear()
            if asr_backfill.has_outstanding():
                asr_backfill.obligations_event().set()


async def _wait_until_asr_healthy() -> bool:
    """Poll the ASR synthetic-inference probe until a real transcription succeeds.

    Reuses the same probe shape that meeting-start preflight and the recovery
    supervisor use, so a backend healthy enough to admit a meeting is healthy
    enough to back-fill. Tolerant of a long pod rollout: it never restarts the
    pod itself (the recovery supervisor owns that lever); it just waits on a
    capped backoff. Returns True once the probe passes.
    """
    await asyncio.sleep(DEBOUNCE_S)
    cfg = state.config
    asr_url = cfg.asr_vllm_url
    asr_model = cfg.asr_model
    histogram = state.metrics.asr_request_rtt_ms
    started = time.monotonic()
    interval = POLL_INTERVAL_S

    while True:
        result = await asr_synthetic_probe(asr_url, asr_model, histogram)
        if result.ok:
            logger.info("asr_backfill: ASR backend healthy after %.0fs", time.monotonic() - started)
            return True
        interval = min(POLL_INTERVAL_MAX_S, interval * 1.5)
        await asyncio.sleep(interval)


async def _discharge_all_obligations() -> None:
    """Discharge every meeting that currently carries an outstanding obligation."""
    for meeting_id in asr_backfill.outstanding_meeting_ids():
        try:
            await _backfill_meeting(meeting_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("asr_backfill: meeting=%s discharge failed", meeting_id)


def _make_asr_client(base_url: str) -> httpx.AsyncClient:
    """Isolated httpx client for back-fill POSTs (a seam tests can override).

    Deliberately NOT the live backend's client: the back-fill runs after stop
    and must not share the live singleton's connection state or timing.
    """
    return httpx.AsyncClient(timeout=_ASR_TIMEOUT_S)


async def _backfill_meeting(meeting_id: str) -> None:
    """Re-transcribe one stopped meeting's unresolved ranges into its journal.

    Isolated end to end: reads the frozen ``recording.pcm``, POSTs each range to
    the recovered ASR endpoint through a fresh client, and appends the result
    straight to ``meeting_id``'s journal (never ``state.current_meeting``). A
    range already present in the journal (deterministic segment_id) is skipped as
    already done. A retriable failure retains the range for a later cycle;
    success (including a legitimately-empty transcription) resolves it. The
    obligation is committed once at the end, evicting only confirmed ranges.
    """
    ranges = await asr_backfill.load_ranges(meeting_id)
    if not ranges:
        await asr_backfill.commit(meeting_id, [], set())
        return
    if state.storage is None or state.config is None:
        return

    asr_url = state.config.asr_vllm_url
    model = await resolve_served_model(asr_url, state.config.asr_model)
    if not model:
        # Backend not ready enough to name its model: leave the obligation intact
        # so the next cycle retries (the meeting stays registered outstanding).
        logger.warning(
            "asr_backfill: no served model at %s; deferring meeting=%s", asr_url, meeting_id
        )
        return

    language_pair = list(ranges[0].get("language_pair") or [])
    system_prompt = _system_prompt_for(language_pair)
    pcm_path = _resolve_pcm_path(meeting_id, ranges)
    if pcm_path is None or not pcm_path.exists():
        # The audio is gone (e.g. a finalize cleanup removed it): nothing can be
        # back-filled, so resolve every range to stop an unfulfillable retry loop.
        logger.error(
            "asr_backfill: recording.pcm missing for meeting=%s; abandoning %d range(s)",
            meeting_id,
            len(ranges),
        )
        await asr_backfill.commit(meeting_id, [], {r["segment_id"] for r in ranges})
        return

    transport = os.environ.get("SCRIBE_ASR_TRANSPORT", "chat")
    if transport not in ("chat", "transcriptions"):
        transport = "chat"

    already = _journal_segment_ids(meeting_id)
    resolved_ids: set[str] = set()
    survivors: list[dict] = []
    appended_any = False

    async with _make_asr_client(asr_url) as client:
        with pcm_path.open("rb") as fh:
            appended_any = await _drain_ranges(
                client=client,
                fh=fh,
                ranges=ranges,
                meeting_id=meeting_id,
                asr_url=asr_url,
                model=model,
                system_prompt=system_prompt,
                language_pair=language_pair,
                transport=transport,
                already=already,
                resolved_ids=resolved_ids,
                survivors=survivors,
            )

    if appended_any:
        try:
            state.storage.flush_journal(meeting_id)
        except Exception:
            logger.exception("asr_backfill: journal flush failed meeting=%s", meeting_id)

    await asr_backfill.commit(meeting_id, survivors, resolved_ids)


async def _drain_ranges(
    *,
    client: httpx.AsyncClient,
    fh,
    ranges: list[dict],
    meeting_id: str,
    asr_url: str,
    model: str,
    system_prompt: str,
    language_pair: list[str],
    transport: str,
    already: set[str],
    resolved_ids: set[str],
    survivors: list[dict],
) -> bool:
    """Transcribe each unresolved range into the meeting journal.

    Mutates ``resolved_ids`` / ``survivors`` in place (the caller commits them)
    and returns whether any event was appended (so the caller flushes). Split out
    of ``_backfill_meeting`` to keep the open-client + open-file nesting shallow.
    """
    appended_any = False
    for rec in ranges:
        seg = rec["segment_id"]
        start = int(rec["start"])
        end = int(rec["end"])
        if seg in already:
            resolved_ids.add(seg)  # a prior pass already back-filled this range
            continue
        fh.seek(start)
        pcm = fh.read(max(0, end - start))
        if not pcm:
            resolved_ids.add(seg)  # no audio behind the range: nothing to do
            continue

        try:
            text, lang = await transcribe_audio_chunk(
                client=client,
                asr_url=asr_url,
                model=model,
                audio_b64=encode_pcm16_to_wav_b64(pcm),
                system_prompt=system_prompt,
                transport=transport,  # type: ignore[arg-type]
                # Back-fill is the lowest-priority load on the shared vLLM
                # scheduler: minutes-old audio must never preempt live work.
                priority=50,
            )
        except (httpx.HTTPError, KeyError, IndexError) as exc:
            _route_range_failure(rec, exc, meeting_id, survivors, resolved_ids)
            continue

        if text:
            state.storage.append_event(
                meeting_id, _build_event(seg, start, end, text, lang, language_pair)
            )
            appended_any = True
        # Success-GATE: a 200 (even an empty transcription, which a healthy
        # backend legitimately returns for silence) confirms the range.
        resolved_ids.add(seg)
        await asyncio.sleep(REPLAY_ITEM_SPACING_S)

    return appended_any


def _route_range_failure(
    rec: dict,
    exc: BaseException,
    meeting_id: str,
    survivors: list[dict],
    resolved_ids: set[str],
) -> None:
    """Retain a retriable range for retry; abandon a non-retriable or exhausted one.

    A 5xx / transport fault can plausibly succeed on a later cycle, so the range
    is kept (attempt bumped) and NOT evicted. A 4xx / parse error cannot be fixed
    by replaying the same bytes, and a range past ``MAX_BACKFILL_ATTEMPTS`` must
    not spin forever, so both are abandoned with a loud log (the gap stays, but
    the audio is still on disk for a manual reprocess).
    """
    rec["attempt_count"] = int(rec.get("attempt_count", 0)) + 1
    seg = rec["segment_id"]
    if not _is_retriable_asr_error(exc):
        logger.warning(
            "asr_backfill: non-retriable error, abandoning range meeting=%s seg=%s: %s",
            meeting_id,
            seg,
            exc,
        )
        resolved_ids.add(seg)
        return
    if rec["attempt_count"] >= asr_backfill.MAX_BACKFILL_ATTEMPTS:
        logger.error(
            "asr_backfill: range exhausted after %d attempts, abandoning meeting=%s seg=%s",
            rec["attempt_count"],
            meeting_id,
            seg,
        )
        resolved_ids.add(seg)
        return
    logger.warning(
        "asr_backfill: retriable error, retaining range meeting=%s seg=%s attempt=%d: %s",
        meeting_id,
        seg,
        rec["attempt_count"],
        exc,
    )
    survivors.append(rec)


def _build_event(
    seg: str, start: int, end: int, text: str, lang: str | None, language_pair: list[str]
) -> TranscriptEvent:
    """Build the final TranscriptEvent for a back-filled range.

    ``start`` / ``end`` are ``recording.pcm`` byte offsets; the transcript
    timestamps are byte / 2 / sample-rate. An out-of-pair ASR language tag is
    mapped to the first pair language so the renderer (which filters on the pair)
    does not silently drop the recovered line.
    """
    start_ms = int((start // _BYTES_PER_SAMPLE) / _SAMPLE_RATE * 1000)
    end_ms = int((end // _BYTES_PER_SAMPLE) / _SAMPLE_RATE * 1000)
    resolved_lang = lang or "unknown"
    if language_pair and resolved_lang not in language_pair:
        resolved_lang = language_pair[0]
    return TranscriptEvent(
        segment_id=seg,
        revision=1,
        is_final=True,
        start_ms=start_ms,
        end_ms=end_ms,
        language=resolved_lang,
        text=text,
    )


def _system_prompt_for(language_pair: list[str]) -> str:
    """Build the production ASR system prompt for a language pair.

    Reuses ``VllmASRBackend._build_system_prompt`` via a throwaway instance so
    the back-fill biases the model identically to the live path (no client is
    started; the method is pure string building).
    """
    from meeting_scribe.backends.asr_vllm import VllmASRBackend

    return VllmASRBackend(languages=list(language_pair))._build_system_prompt()


def _resolve_pcm_path(meeting_id: str, ranges: list[dict]):
    """Locate the frozen recording.pcm, preferring the live storage layout.

    Storage is the source of truth for a stopped meeting's dir (same as the
    finalize path); the obligation's stored ``pcm_path`` is the fallback.
    """
    storage = state.storage
    if storage is not None:
        try:
            candidate = storage.get_meeting_dir(meeting_id) / "audio" / "recording.pcm"
            if candidate.exists():
                return candidate
        except Exception:
            pass
    stored = ranges[0].get("pcm_path") if ranges else None
    if stored:
        from pathlib import Path

        return Path(stored)
    return None


def _journal_segment_ids(meeting_id: str) -> set[str]:
    """Segment ids already present as final events in a meeting's journal.

    Read once per discharge pass so an already-back-filled range (deterministic
    segment_id) is skipped instead of re-POSTed, keeping a retry idempotent even
    before the journal dedup runs on read.
    """
    import json as _json

    storage = state.storage
    if storage is None:
        return set()
    try:
        path = storage.get_meeting_dir(meeting_id) / "journal.jsonl"
    except Exception:
        return set()
    if not path.exists():
        return set()
    seen: set[str] = set()
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        try:
            obj = _json.loads(line)
        except ValueError:
            continue
        seg = obj.get("segment_id")
        if seg and obj.get("is_final") and (obj.get("text") or "").strip():
            seen.add(seg)
    return seen
