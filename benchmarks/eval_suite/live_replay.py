"""In-process live-ASR replay driver for the improvement eval-suite.

The offline ``reprocess_meeting`` path does NOT exercise the live segmenter: it
transcribes diarize-aligned chunks with the stateless one-shot helper and
ignores ``SCRIBE_ASR_BUFFER_SECONDS`` / the live ``VllmASRBackend`` buffer
entirely. So segmentation (v1) and rolling-history language hints (v3a) have no
effect under reprocess. This driver instead feeds the archived ``recording.pcm``
through the REAL :class:`VllmASRBackend` buffer in-process, 20 ms at a time, so
the variant's ``SCRIBE_ASR_SEGMENTER`` / buffer / transport / romaji-guard env
drives the actual production code path.

It is deliberately lighter than the WebSocket-into-sidecar approach: the live
buffering, ``_trim_quiet_edges``, ``pick_language_hint`` and every ASR-side
guard are the same module under test, but there is no systemd restart, no
cross-clone sync, and no front-end. ``state.current_meeting`` is left None so the
backend stays on its synchronous yield path (no audio_writer / translation queue
needed); the caller translates the returned events separately when it needs the
MT-side metrics.

Audio is read **read-only** from the original corpus dir; nothing here writes
under the repo (the engine's :mod:`artifact_io` guard owns persistence).
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

SAMPLE_RATE = 16000
_CHUNK_SAMPLES = SAMPLE_RATE // 50  # 20 ms, matches the live WS frame cadence
_CHUNK_BYTES = _CHUNK_SAMPLES * 2


def _read_raw_pcm16(path: Path) -> bytes:
    """Return raw s16le mono PCM bytes from an archived ``recording.pcm``.

    Archives store bare little-endian int16 mono at 16 kHz (NO WAV container),
    so this is a plain read, not ``wave.open``. A trailing odd byte (truncated
    final sample) is dropped, mirroring ``reprocess``'s raw reader.
    """
    raw = Path(path).read_bytes()
    if len(raw) % 2:
        raw = raw[:-1]
    return raw


def _slice_pcm(
    pcm: bytes, window_ms: tuple[int, int] | None, max_seconds: float | None
) -> tuple[bytes, int]:
    """Clip the PCM to a window / duration cap. Returns (pcm, start_sample)."""
    start_sample = 0
    if window_ms is not None:
        start_sample = int(window_ms[0] / 1000.0 * SAMPLE_RATE)
        end_sample = int(window_ms[1] / 1000.0 * SAMPLE_RATE)
        pcm = pcm[start_sample * 2 : end_sample * 2]
    if max_seconds is not None:
        cap_bytes = int(max_seconds * SAMPLE_RATE) * 2
        pcm = pcm[:cap_bytes]
    return pcm, start_sample


def _event_to_dict(ev: Any) -> dict[str, Any]:
    """Project a TranscriptEvent into the journal-row shape metrics expect."""
    return {
        "segment_id": getattr(ev, "segment_id", None),
        "revision": getattr(ev, "revision", 1),
        "is_final": getattr(ev, "is_final", True),
        "start_ms": int(getattr(ev, "start_ms", 0)),
        "end_ms": int(getattr(ev, "end_ms", 0)),
        "language": getattr(ev, "language", None),
        "text": getattr(ev, "text", "") or "",
    }


def _build_speaker_timeline(meeting_dir: Path):
    """Build a ``(start_ms, end_ms) -> cluster_id | None`` lookup from the
    diarized journal, for the per-speaker sticky-language variant (v3b).

    The live backend cannot know the speaker at ASR time (diarization resolves
    asynchronously, after the segment is emitted), so per-speaker language
    history is impossible in the live path without an oracle. Here we hand the
    backend the GROUND-TRUTH speaker spans from the recorded journal: the
    cluster with the most temporal overlap with a buffer's [start_ms, end_ms]
    wins. This measures the UPPER BOUND of per-speaker sticky language (perfect
    speaker labels, zero diarization latency) vs the global rolling hint - if it
    does not beat global here, live diarization (noisier, delayed) will not."""
    journal = Path(meeting_dir) / "journal.jsonl"
    spans: list[tuple[int, int, int]] = []
    if journal.exists():
        for line in journal.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not ev.get("is_final", True):
                continue
            sp = ev.get("speakers") or []
            if not sp:
                continue
            cid = sp[0].get("_raw_cluster_id", sp[0].get("cluster_id"))
            if cid is None:
                continue
            spans.append((int(ev.get("start_ms", 0)), int(ev.get("end_ms", 0)), int(cid)))
    spans.sort()

    def lookup(start_ms: int, end_ms: int) -> int | None:
        best_cid: int | None = None
        best_overlap = 0
        for s, e, cid in spans:
            if s >= end_ms:
                break
            overlap = min(e, end_ms) - max(s, start_ms)
            if overlap > best_overlap:
                best_overlap, best_cid = overlap, cid
        return best_cid

    return lookup


async def replay_asr(
    meeting_dir: Path,
    asr_url: str,
    languages: list[str],
    *,
    window_ms: tuple[int, int] | None = None,
    max_seconds: float | None = None,
) -> dict[str, Any]:
    """Drive the live ASR buffer over a meeting's archived audio in-process.

    Returns ``{"events": [...], "n_chunks": int, "audio_seconds": float}`` where
    each event is a journal-shaped dict (no translation yet). The variant env
    (``SCRIBE_ASR_SEGMENTER`` etc.) must already be applied in ``os.environ`` by
    the caller, because the backend reads it at construction.

    Raises whatever the GPU admission layer raises (AdmissionRefused /
    PreemptedByProd) so the engine can mark the variant partial and requeue.
    """
    from meeting_scribe.backends.asr_vllm import VllmASRBackend

    pcm_path = Path(meeting_dir) / "audio" / "recording.pcm"
    if not pcm_path.exists():
        return {"events": [], "n_chunks": 0, "audio_seconds": 0.0, "skipped": "no recording.pcm"}

    pcm, start_sample = _slice_pcm(_read_raw_pcm16(pcm_path), window_ms, max_seconds)
    audio_seconds = len(pcm) / 2 / SAMPLE_RATE

    events: list[dict[str, Any]] = []

    async def _collect(ev: Any) -> None:
        d = _event_to_dict(ev)
        if (d.get("text") or "").strip():
            events.append(d)

    # Offline replay has no meeting clock, so the backend logs an
    # audio_wall_at_start warning per emit. That field only drives the TTS SLA
    # (irrelevant here); start/end are stamped from sample offsets. Quiet it so
    # the eval log is not flooded with one warning per segment.
    _asr_log = logging.getLogger("meeting_scribe.backends.asr_vllm")
    _prev_level = _asr_log.level
    _asr_log.setLevel(logging.ERROR)

    # SCRIBE_ASR_BUFFER_SECONDS is a DEFAULT-ARGUMENT value on VllmASRBackend,
    # so it is frozen at import time. In the live server the env is set before
    # the process starts; here we set it per variant AFTER import, so we must
    # pass it explicitly or a buffer sweep would silently stay at 3.5s.
    buffer_seconds = float(os.environ.get("SCRIBE_ASR_BUFFER_SECONDS", "3.5"))
    backend = VllmASRBackend(base_url=asr_url, languages=languages, buffer_seconds=buffer_seconds)
    # v3b: feed the backend an oracle speaker timeline so per-speaker sticky
    # language can key history by the diarized speaker. Only built when the
    # variant requests it (the backend ignores it otherwise).
    if os.environ.get("SCRIBE_LANG_STICKY_PERSPEAKER") == "1":
        backend.set_speaker_timeline(_build_speaker_timeline(Path(meeting_dir)))
    backend.set_event_callback(_collect)
    await backend.start()
    try:
        sample_cursor = start_sample
        for i in range(0, len(pcm) - 1, _CHUNK_BYTES):
            chunk = pcm[i : i + _CHUNK_BYTES]
            if len(chunk) < 2:
                break
            await backend.process_audio_bytes(chunk, sample_offset=sample_cursor)
            sample_cursor += len(chunk) // 2
        async for _ev in backend.flush():
            d = _event_to_dict(_ev)
            if (d.get("text") or "").strip():
                events.append(d)
    finally:
        await backend.stop()
        _asr_log.setLevel(_prev_level)

    events.sort(key=lambda e: e.get("start_ms", 0))
    return {
        "events": events,
        "n_chunks": (len(pcm) // _CHUNK_BYTES),
        "audio_seconds": round(audio_seconds, 1),
    }


def meeting_language_pair(meeting_dir: Path) -> list[str]:
    """Best-effort language pair for a meeting (meta.json, else en/ja default)."""
    meta_path = Path(meeting_dir) / "meta.json"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text())
        except json.JSONDecodeError, OSError:
            meta = {}
        pair = meta.get("language_pair") or meta.get("languages")
        if isinstance(pair, list) and pair:
            return [str(c).lower() for c in pair]
    return ["en", "ja"]
