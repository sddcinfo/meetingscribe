"""Meeting CRUD + read endpoints (everything except start/stop/finalize).

Thirteen routes that read or mutate a single meeting's recorded
artifacts:

* ``/api/meetings`` (GET) - list every meeting on disk with a short
  summary preview.
* Per-segment / per-meeting reads: ``/tts/{segment_id}``,
  ``/audio``, ``/timeline``, ``/export``, ``/summary``,
  ``/versions``, ``/versions/diff``.
* ``/api/meetings/{id}/ask`` - SSE-streaming Q&A over the transcript.
* ``/api/meetings/{id}`` GET / PATCH / DELETE - full read, partial
  update (currently just ``is_favorite``), full removal (refuses
  while the meeting is the active recording).

The two summary-translation helpers (``_translate_text_via_vllm``,
``_translate_summary``) live here too - the only caller is
``GET /summary?lang=…``, no point relocating them to a generic
helper module.
"""

from __future__ import annotations

import json as _json
import logging
import shutil
import struct as _struct
from contextlib import suppress

import fastapi
from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response, StreamingResponse

from meeting_scribe.runtime import state
from meeting_scribe.server_support.meeting_artifacts import prefer_event
from meeting_scribe.server_support.safe_paths import _safe_meeting_dir, _safe_segment_path
from meeting_scribe.server_support.summary_normalize import (
    apply_speaker_corrections,
    build_name_map,
    refresh_summary_stats,
)

logger = logging.getLogger(__name__)

router = APIRouter()


class SummaryTranslationUnavailable(Exception):
    """The summary could not be translated because the vLLM translation
    backend was unavailable or returned an error.

    Raised (not swallowed) so the ``GET /summary?lang=…`` endpoint can
    return a clean error and, crucially, NOT write a half- or
    un-translated ``summary_{lang}.json`` cache. A poisoned cache (the
    original English text saved under a non-English code) is permanent:
    every later request serves it without retrying. Failing loudly keeps
    the cache honest and lets the UI offer a retry.
    """


@router.get("/api/meetings")
async def list_meetings() -> JSONResponse:
    """List all meetings with metadata + short summary.

    Extracts `executive_summary` and first topic from summary.json so the
    meetings list can show context without a second fetch per meeting.
    """
    meetings_dir = state.storage._meetings_dir
    results = []
    if meetings_dir.exists():
        for d in meetings_dir.iterdir():
            meta_path = d / "meta.json"
            if not meta_path.exists():
                continue
            try:
                meta = _json.loads(meta_path.read_text())
                journal_path = d / "journal.jsonl"
                event_count = 0
                if journal_path.exists():
                    event_count = sum(1 for _ in journal_path.open())

                summary_path = d / "summary.json"
                executive_summary = None
                topics_preview: list[str] = []
                if summary_path.exists():
                    try:
                        sdata = _json.loads(summary_path.read_text())
                        es = sdata.get("executive_summary")
                        if isinstance(es, str):
                            executive_summary = es
                        topics_raw = sdata.get("topics", [])
                        if isinstance(topics_raw, list):
                            for t in topics_raw[:5]:
                                if isinstance(t, str):
                                    topics_preview.append(t)
                                elif isinstance(t, dict) and "title" in t:
                                    topics_preview.append(str(t["title"]))
                    except Exception:
                        pass  # malformed summary.json - listing degrades to no preview, not a 500

                # Phase B progress sidecar - present while a meeting is
                # finalizing in the background or while a failure-terminal
                # state is awaiting Reprocess / Dismiss. Surfaced here
                # so the landing page can hydrate ``_bgFinalizeTrackers``
                # without waiting for a WS event after a page reload.
                phase_b_progress = None
                try:
                    phase_b_progress = state.storage.read_phase_b_progress(meta["meeting_id"])
                except Exception:
                    phase_b_progress = None

                results.append(
                    {
                        "meeting_id": meta["meeting_id"],
                        "state": meta["state"],
                        "created_at": meta.get("created_at", ""),
                        "event_count": event_count,
                        "has_room": (d / "room.json").exists(),
                        "has_speakers": (d / "speakers.json").exists(),
                        "has_summary": summary_path.exists(),
                        "has_timeline": (d / "timeline.json").exists(),
                        "has_slides": (d / "slides" / "active_deck_id").exists(),
                        "executive_summary": executive_summary,
                        "topics": topics_preview,
                        "is_favorite": bool(meta.get("is_favorite", False)),
                        "phase_b_progress": phase_b_progress,
                    }
                )
            except Exception:
                continue

    # Strict chronological order (newest first). Favorites used to rise
    # to the top here, but that reshuffled the timeline whenever a star
    # was toggled. The UI now has a separate "Favorites" tab that filters
    # the list, so favoriting can leave the chronological order intact.
    results.sort(key=lambda m: m["created_at"], reverse=True)
    return JSONResponse({"meetings": results})


@router.get("/api/meetings/{meeting_id}/tts/{segment_id}")
async def get_tts_audio(meeting_id: str, segment_id: str) -> fastapi.responses.Response:
    """Get synthesized TTS audio for a specific segment."""
    from fastapi.responses import FileResponse

    tts_path = _safe_segment_path(meeting_id, "tts", f"{segment_id}.wav")
    if not tts_path or not tts_path.exists():
        return JSONResponse({"error": "No TTS audio for this segment"}, status_code=404)
    return FileResponse(tts_path, media_type="audio/wav")


_AUDIO_BYTES_PER_SEC = 16000 * 2  # s16le 16 kHz mono
_AUDIO_WAV_HEADER_BYTES = 44
_AUDIO_STREAM_CHUNK = 64 * 1024  # 64 KiB; 8x the prior 8 KiB to cut yield count


def _build_wav_header(pcm_size: int) -> bytes:
    sample_rate = 16000
    channels = 1
    bits_per_sample = 16
    return _struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + pcm_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        sample_rate,
        sample_rate * channels * bits_per_sample // 8,
        channels * bits_per_sample // 8,
        bits_per_sample,
        b"data",
        pcm_size,
    )


def _parse_byte_range(header_value: str, total_size: int) -> tuple[int, int] | None:
    """Parse an HTTP ``Range: bytes=...`` header.

    Returns ``(start, end)`` inclusive, or ``None`` if the header is
    malformed or out of range. Only the first range spec is honoured -
    multipart ranges are rare for ``<audio>`` elements and rejecting
    them keeps the streaming logic single-file.
    """
    prefix = "bytes="
    if not header_value.startswith(prefix):
        return None
    first_spec = header_value[len(prefix) :].split(",", 1)[0].strip()
    if "-" not in first_spec:
        return None
    start_s, _, end_s = first_spec.partition("-")
    try:
        if start_s == "":
            n = int(end_s)
            if n <= 0:
                return None
            return max(0, total_size - n), total_size - 1
        start = int(start_s)
        end = int(end_s) if end_s else total_size - 1
    except ValueError:
        return None
    if start < 0 or end >= total_size or start > end:
        return None
    return start, end


@router.get("/api/meetings/{meeting_id}/audio")
async def get_meeting_audio(
    meeting_id: str, request: fastapi.Request
) -> fastapi.responses.Response:
    """Stream meeting audio as WAV with HTTP Range support.

    Query params (orthogonal to ``Range``): ``start_ms`` (default 0),
    ``end_ms`` (default full duration). These select the underlying
    audio span the WAV represents - used by the segment-playback path
    where the client wants a specific transcript span.

    ``Range: bytes=...`` selects a byte slice of the WAV response and
    returns ``206 Partial Content``. The PCM is streamed from disk in
    64 KiB chunks (no full-file read into memory) so seek-driven
    range requests on a 1+ hour meeting (~200 MB PCM) start playing
    immediately instead of pre-buffering the whole file.
    """
    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir:
        return JSONResponse({"error": "Invalid meeting ID"}, status_code=400)
    pcm_path = meeting_dir / "audio" / "recording.pcm"
    if not pcm_path.exists():
        return JSONResponse({"error": "No audio recording"}, status_code=404)

    start_ms = int(request.query_params.get("start_ms", 0))
    end_ms_param = request.query_params.get("end_ms")
    total_duration = state.storage.audio_duration_ms(meeting_id)
    end_ms = int(end_ms_param) if end_ms_param else total_duration

    # Clamp the ms span to what's actually on disk.
    start_ms = max(0, min(start_ms, total_duration))
    end_ms = max(start_ms, min(end_ms, total_duration))

    audio_offset_ms = state.storage.audio_offset_ms(meeting_id)
    pcm_start_byte = int(max(0, start_ms - audio_offset_ms) / 1000 * _AUDIO_BYTES_PER_SEC)
    pcm_end_byte = int(max(0, end_ms - audio_offset_ms) / 1000 * _AUDIO_BYTES_PER_SEC)
    pcm_size = pcm_end_byte - pcm_start_byte
    if pcm_size <= 0:
        return JSONResponse({"error": "No audio in range"}, status_code=404)

    header = _build_wav_header(pcm_size)
    total_size = _AUDIO_WAV_HEADER_BYTES + pcm_size

    range_header = request.headers.get("range")
    is_range_request = False
    range_start = 0
    range_end = total_size - 1
    if range_header:
        parsed = _parse_byte_range(range_header, total_size)
        if parsed is None:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{total_size}"},
            )
        range_start, range_end = parsed
        is_range_request = True

    def stream():
        cursor = range_start
        end_inclusive = range_end
        # WAV header portion of the response stream lives at bytes [0, 44).
        if cursor < _AUDIO_WAV_HEADER_BYTES:
            header_end_excl = min(end_inclusive + 1, _AUDIO_WAV_HEADER_BYTES)
            yield header[cursor:header_end_excl]
            cursor = header_end_excl
        # PCM portion lives at [44, total_size). Map response-byte cursor
        # back to PCM-file offset.
        if cursor <= end_inclusive:
            file_offset = pcm_start_byte + (cursor - _AUDIO_WAV_HEADER_BYTES)
            remaining = end_inclusive - cursor + 1
            with open(pcm_path, "rb") as f:
                f.seek(file_offset)
                while remaining > 0:
                    chunk = f.read(min(_AUDIO_STREAM_CHUNK, remaining))
                    if not chunk:
                        break
                    yield chunk
                    remaining -= len(chunk)

    response_headers = {
        "Content-Length": str(range_end - range_start + 1),
        "Accept-Ranges": "bytes",
    }
    if is_range_request:
        response_headers["Content-Range"] = f"bytes {range_start}-{range_end}/{total_size}"

    return StreamingResponse(
        stream(),
        media_type="audio/wav",
        status_code=206 if is_range_request else 200,
        headers=response_headers,
    )


@router.get("/api/meetings/{meeting_id}/timeline")
async def get_timeline(meeting_id: str) -> JSONResponse:
    """Get the timeline manifest for podcast player and speaker lane view."""
    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir:
        return JSONResponse({"error": "Invalid meeting ID"}, status_code=400)
    path = meeting_dir / "timeline.json"
    if not path.exists():
        return JSONResponse({"error": "No timeline"}, status_code=404)
    segments = _json.loads(path.read_text())
    if isinstance(segments, list):
        duration_ms = max((s.get("end_ms", 0) for s in segments), default=0)
    else:
        duration_ms = segments.get("duration_ms", 0)
        segments = segments.get("segments", [])

    # Include speaker lanes if available
    lanes_path = meeting_dir / "speaker_lanes.json"
    speaker_lanes = {}
    if lanes_path.exists():
        speaker_lanes = _json.loads(lanes_path.read_text())

    # Include detected speaker info. Read into a local: this is a GET for
    # an arbitrary meeting_id, so it must not clobber state.detected_speakers,
    # which belongs to the live recording meeting (and holds DetectedSpeaker
    # objects, not the raw dicts loaded from disk here).
    speakers_path = meeting_dir / "detected_speakers.json"
    detected_speakers: list = []
    if speakers_path.exists():
        detected_speakers = _json.loads(speakers_path.read_text())

    return JSONResponse(
        {
            "duration_ms": duration_ms,
            "segments": segments,
            "speaker_lanes": speaker_lanes,
            "speakers": detected_speakers,
        }
    )


@router.get("/api/meetings/{meeting_id}/export")
async def export_meeting(
    meeting_id: str, format: str = "md", lang: str | None = None
) -> fastapi.responses.Response:
    """Export meeting in various formats.

    Query params:
        format: "md" (Markdown), "txt" (plain text), "html" (email),
                "zip" (full archive)
        lang: "en" or "ja" - for ``txt`` filters the transcript by
              language; for ``html`` selects the translated summary
              cache (``summary_{lang}.json``) so "Copy for email"
              follows the operator's in-modal language toggle.
    """
    from meeting_scribe.export import (
        meeting_to_email_html,
        meeting_to_markdown,
        meeting_to_zip,
        transcript_to_text,
    )

    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir or not meeting_dir.exists():
        return JSONResponse({"error": "Meeting not found"}, status_code=404)

    requested_lang = (lang or "").strip().lower() or None

    if format == "md":
        content: str | bytes = meeting_to_markdown(meeting_dir)
        return fastapi.responses.Response(
            content=content,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="meeting-{meeting_id}.md"'},
        )
    elif format == "html":
        # Email-paste-ready HTML: served inline (no Content-Disposition)
        # so the browser previews it and the Copy-for-email button can
        # fetch the bytes for the clipboard write.
        content = meeting_to_email_html(meeting_dir, lang=requested_lang)
        return fastapi.responses.Response(
            content=content,
            media_type="text/html; charset=utf-8",
        )
    elif format == "txt":
        journal = meeting_dir / "journal.jsonl"
        if not journal.exists():
            return JSONResponse({"error": "No transcript"}, status_code=404)
        content = transcript_to_text(journal, lang=requested_lang)
        lang_suffix = f"-{requested_lang}" if requested_lang else ""
        return fastapi.responses.Response(
            content=content,
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="transcript-{meeting_id}{lang_suffix}.txt"'
            },
        )
    elif format == "zip":
        content = meeting_to_zip(meeting_dir)
        return fastapi.responses.Response(
            content=content,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="meeting-{meeting_id}.zip"'},
        )
    else:
        return JSONResponse({"error": f"Unknown format: {format}"}, status_code=400)


async def _translate_text_via_vllm(text: str, target_lang: str) -> str:
    """Translate a single text string via the live vLLM translation backend.

    Raises :class:`SummaryTranslationUnavailable` on any failure (backend
    not ready, network error, HTTP error, empty response). The caller must
    let it propagate so a failed translation is never cached as if it had
    succeeded. Empty / whitespace-only input is returned as-is: there is
    nothing to translate and that is not a failure.
    """
    if not text or not text.strip():
        return text
    if state.translate_backend is None:
        raise SummaryTranslationUnavailable("translation backend not initialized")
    client = getattr(state.translate_backend, "_client", None)
    model = getattr(state.translate_backend, "_model", None)
    if client is None or model is None:
        raise SummaryTranslationUnavailable("translation backend not ready (no client/model)")
    from meeting_scribe.languages import LANGUAGE_REGISTRY

    target_name = (
        LANGUAGE_REGISTRY[target_lang].name if target_lang in LANGUAGE_REGISTRY else target_lang
    )
    try:
        resp = await client.post(
            f"{state.config.translate_vllm_url.rstrip('/')}/v1/chat/completions",
            json={
                "model": model,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            f"Translate the user's text into {target_name}. "
                            f"Preserve markdown, line breaks, and any speaker "
                            f"labels (e.g. 'Speaker 1:'). Return only the "
                            f"translation - no preamble, no quotation marks."
                        ),
                    },
                    {"role": "user", "content": text},
                ],
                "temperature": 0.2,
                "max_tokens": min(2048, max(64, int(len(text) * 1.5))),
                "stream": False,
                "chat_template_kwargs": {"enable_thinking": False},
                "priority": 10,
            },
        )
        resp.raise_for_status()
        out = resp.json()["choices"][0]["message"]["content"].strip()
        if not out:
            raise SummaryTranslationUnavailable("translation backend returned empty text")
        return out
    except SummaryTranslationUnavailable:
        raise
    except Exception as exc:
        logger.warning("Summary text translation failed: %s", exc)
        raise SummaryTranslationUnavailable(str(exc)) from exc


async def _translate_summary(summary: dict, target_lang: str) -> dict:
    """Translate every user-visible text field in a summary dict.

    Walks the v2 summary schema (executive_summary, key_insights[],
    action_items[], topics[], decisions[], key_quotes[]) and translates
    the textual leaves. Speaker names, cluster_ids, dates, and other
    non-prose fields are left intact.
    """
    out = _json.loads(_json.dumps(summary))  # deep copy via JSON

    if isinstance(out.get("executive_summary"), str):
        out["executive_summary"] = await _translate_text_via_vllm(
            out["executive_summary"], target_lang
        )

    for insight in out.get("key_insights", []) or []:
        if isinstance(insight.get("title"), str):
            insight["title"] = await _translate_text_via_vllm(insight["title"], target_lang)
        if isinstance(insight.get("description"), str):
            insight["description"] = await _translate_text_via_vllm(
                insight["description"], target_lang
            )

    for item in out.get("action_items", []) or []:
        if isinstance(item.get("category"), str):
            item["category"] = await _translate_text_via_vllm(item["category"], target_lang)
        if isinstance(item.get("task"), str):
            item["task"] = await _translate_text_via_vllm(item["task"], target_lang)

    for topic in out.get("topics", []) or []:
        if isinstance(topic.get("title"), str):
            topic["title"] = await _translate_text_via_vllm(topic["title"], target_lang)
        if isinstance(topic.get("description"), str):
            topic["description"] = await _translate_text_via_vllm(topic["description"], target_lang)

    if isinstance(out.get("decisions"), list):
        out["decisions"] = [
            await _translate_text_via_vllm(d, target_lang) if isinstance(d, str) else d
            for d in out["decisions"]
        ]

    for q in out.get("key_quotes", []) or []:
        if isinstance(q, dict) and isinstance(q.get("text"), str):
            q["text"] = await _translate_text_via_vllm(q["text"], target_lang)

    out.setdefault("translation_meta", {})["language"] = target_lang
    return out


@router.get("/api/meetings/{meeting_id}/summary-status")
async def get_summary_status(meeting_id: str) -> JSONResponse:
    """Return the summary-generation status envelope.

    Separate from ``/summary`` so the UI can distinguish:
      * 200 with status=complete → summary.json should exist; fetch it.
      * 200 with status=error → render the user-safe message + retry CTA.
      * 200 with status=generating → spinner; poll again.
      * 404 → no attempt has been made yet.

    Never proxies raw exception text. Marks STALE on the fly when the
    journal hash diverges from the saved one (e.g. after a reprocess).
    """
    from meeting_scribe.server_support.summary_status import (
        SummaryStatus,
        is_stale,
        read_status,
    )

    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir:
        return JSONResponse({"error": "Invalid meeting ID"}, status_code=400)
    envelope = read_status(meeting_dir)
    if envelope is None:
        return JSONResponse({"error": "No summary status available"}, status_code=404)
    journal_path = meeting_dir / "journal.jsonl"
    if is_stale(meeting_dir, journal_path):
        envelope = {**envelope, "status": SummaryStatus.STALE.value}
    return JSONResponse(envelope)


# The summary is always authored in English (see SUMMARY_SYSTEM_PROMPT,
# "Report in English"), so ``summary.json`` IS the English copy. Requesting
# ``lang=en`` serves it directly instead of round-tripping English through
# the translator (which is what produced the byte-identical, wasteful
# ``summary_en.json`` caches).
_SUMMARY_NATIVE_LANG = "en"


@router.get("/api/meetings/{meeting_id}/summary")
async def get_meeting_summary(
    meeting_id: str,
    lang: str | None = None,
    refresh: bool = False,
) -> JSONResponse:
    """Get AI-generated meeting summary with speaker name corrections applied.

    ``lang``: optional ISO code from the meeting's language pair. When
    given AND the cached translation doesn't exist yet, every text field
    in the summary is translated via the live translation backend and
    cached as ``summary_{lang}.json``. Subsequent requests are instant.

    ``refresh``: when true, ignore any existing translated cache and
    re-translate from scratch. This is the UI "regenerate translation"
    trigger and the recovery path for a stale or previously-poisoned
    cache. The fresh translation is only written back on success: if the
    backend is unavailable the old cache is left untouched and a 503 is
    returned, so a failed regenerate never destroys a good cache.
    """
    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir:
        return JSONResponse({"error": "Invalid meeting ID"}, status_code=400)
    path = meeting_dir / "summary.json"
    if not path.exists():
        return JSONResponse({"error": "No summary available"}, status_code=404)

    # Validate ``lang`` against the meeting's language pair so we don't
    # spawn translations into arbitrary unrelated languages.
    requested_lang = (lang or "").strip().lower() or None
    if requested_lang and requested_lang != _SUMMARY_NATIVE_LANG:
        meta_path = meeting_dir / "meta.json"
        try:
            meeting_meta = _json.loads(meta_path.read_text()) if meta_path.exists() else {}
            valid = set(meeting_meta.get("language_pair", []) or [])
        except Exception:
            valid = set()
        if requested_lang not in valid:
            return JSONResponse(
                {
                    "error": "lang not in this meeting's language pair",
                    "supported": sorted(valid),
                },
                status_code=400,
            )
        # Serve the translated cache if it exists, unless the caller asked
        # for a fresh regeneration.
        cached_path = meeting_dir / f"summary_{requested_lang}.json"
        if cached_path.exists() and not refresh:
            path = cached_path
        else:
            try:
                summary = _json.loads(path.read_text())
                translated = await _translate_summary(summary, requested_lang)
            except SummaryTranslationUnavailable as exc:
                # Leave any existing cache intact and tell the UI it can retry.
                logger.warning("Summary translation to %s unavailable: %s", requested_lang, exc)
                return JSONResponse(
                    {
                        "error": "Translation backend unavailable, try again shortly.",
                        "code": "translation_unavailable",
                        "retryable": True,
                    },
                    status_code=503,
                )
            except Exception as exc:
                logger.exception("Summary translation to %s failed", requested_lang)
                return JSONResponse(
                    {"error": f"Summary translation failed: {exc}"},
                    status_code=500,
                )
            # Only reached when translation fully succeeded: safe to cache.
            cached_path.write_text(_json.dumps(translated, ensure_ascii=False, indent=2))
            path = cached_path

    summary = _json.loads(path.read_text())

    # Refresh ``speaker_stats`` + ``metadata.num_speakers`` from the
    # live journal so a post-finalize cluster merge / rename / re-
    # diarize doesn't leave a phantom speaker stuck in the chip count
    # (2026-05-26 test meeting hit this: 2 real clusters but the
    # summary still claimed 3 speakers because the LLM's frozen
    # stats array carried a pre-consolidation row).
    summary = refresh_summary_stats(summary, meeting_dir)

    # Rewrite "Speaker N" literals using the current
    # detected_speakers.json mapping. Word-boundary regex so "Speaker
    # 3" doesn't match inside "Speaker 30"; full field coverage.
    summary = apply_speaker_corrections(summary, build_name_map(meeting_dir))

    return JSONResponse(summary)


@router.post("/api/meetings/{meeting_id}/ask", response_model=None)
async def ask_meeting(
    meeting_id: str, request: fastapi.Request
) -> fastapi.responses.StreamingResponse | JSONResponse:
    """Ask a question about a meeting transcript. Streams SSE answer chunks."""
    from meeting_scribe.qa import ask_meeting_question

    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir:
        return JSONResponse({"error": "Invalid meeting ID"}, status_code=400)
    if not meeting_dir.exists():
        return JSONResponse({"error": "Meeting not found"}, status_code=404)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    question = body.get("question", "").strip()
    if not question:
        return JSONResponse({"error": "Missing 'question' field"}, status_code=400)
    if len(question) > 2000:
        return JSONResponse({"error": "Question too long (max 2000 chars)"}, status_code=400)

    return fastapi.responses.StreamingResponse(
        ask_meeting_question(
            meeting_dir=meeting_dir,
            question=question,
            vllm_url=state.config.translate_vllm_url,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.delete("/api/meetings/{meeting_id}")
async def delete_meeting(meeting_id: str) -> JSONResponse:
    """Delete a meeting and all its artifacts."""
    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir or not meeting_dir.exists():
        return JSONResponse({"error": "Meeting not found"}, status_code=404)

    # Don't delete the currently active meeting
    if state.current_meeting and state.current_meeting.meeting_id == meeting_id:
        return JSONResponse({"error": "Cannot delete active meeting"}, status_code=400)

    # Don't delete while a background Phase B finalize is still writing. The
    # background-finalize path clears state.current_meeting the moment recording
    # stops (so a new meeting can start), but its finalize task keeps writing to
    # this dir and every storage write does mkdir(parents=True, exist_ok=True) -
    # so an rmtree here would be resurrected as a half-finalized, corrupt dir.
    from meeting_scribe.routes.meeting_lifecycle import _phase_b_tasks

    finalize_task = _phase_b_tasks.get(meeting_id)
    if finalize_task is not None and not finalize_task.done():
        return JSONResponse(
            {"error": "Meeting is finalizing, retry shortly"},
            status_code=409,
        )

    shutil.rmtree(meeting_dir)
    logger.info("Deleted meeting: %s", meeting_id)
    return JSONResponse({"status": "deleted", "meeting_id": meeting_id})


@router.patch("/api/meetings/{meeting_id}")
async def update_meeting(meeting_id: str, request: fastapi.Request) -> JSONResponse:
    """Update editable fields on a meeting's metadata.

    Currently supports: ``is_favorite`` (bool), ``expected_speakers``
    (int 1..12, or null to clear). Only the listed keys are written;
    everything else in the request body is ignored. Persists via the
    storage layer's atomic write-rename so concurrent reads never see a
    half-written meta.json.
    """
    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir or not meeting_dir.exists():
        return JSONResponse({"error": "Meeting not found"}, status_code=404)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "Body must be a JSON object"}, status_code=400)

    try:
        meta = state.storage._read_meta(meeting_id)
    except FileNotFoundError:
        return JSONResponse({"error": "Meeting not found"}, status_code=404)

    changed: list[str] = []
    if "is_favorite" in body:
        new_val = bool(body["is_favorite"])
        if meta.is_favorite != new_val:
            meta.is_favorite = new_val
            changed.append("is_favorite")

    if "expected_speakers" in body:
        raw = body["expected_speakers"]
        if raw is None:
            new_es: int | None = None
        else:
            try:
                new_es = int(raw)
            except TypeError, ValueError:
                return JSONResponse(
                    {"error": "expected_speakers must be int in [1..12] or null"},
                    status_code=400,
                )
            if not 1 <= new_es <= 12:
                return JSONResponse(
                    {"error": "expected_speakers must be int in [1..12] or null"},
                    status_code=400,
                )
        if meta.expected_speakers != new_es:
            meta.expected_speakers = new_es
            changed.append("expected_speakers")

    if not changed:
        return JSONResponse({"meeting_id": meeting_id, "changed": []})

    state.storage._write_meta(meta)
    logger.info("Updated meeting %s: %s", meeting_id, ", ".join(changed))
    return JSONResponse(
        {
            "meeting_id": meeting_id,
            "changed": changed,
            "is_favorite": meta.is_favorite,
            "expected_speakers": meta.expected_speakers,
        }
    )


@router.get("/api/meetings/{meeting_id}")
async def get_meeting(meeting_id: str) -> JSONResponse:
    """Get a specific meeting's full data (meta + transcript + room layout)."""
    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir or not meeting_dir.exists():
        return JSONResponse({"error": "Meeting not found"}, status_code=404)

    result = {}

    # Meta
    meta_path = meeting_dir / "meta.json"
    if meta_path.exists():
        result["meta"] = _json.loads(meta_path.read_text())

    # Room layout
    room_path = meeting_dir / "room.json"
    if room_path.exists():
        result["room"] = _json.loads(room_path.read_text())

    # Transcript events - load and apply speaker corrections.
    # Source priority:
    # 1. journal.jsonl on disk (durable meetings)
    # 2. in-memory ephemeral buffer (Privacy Mode meetings whose
    # journal write was deliberately skipped - see
    # ``meeting_scribe.storage.Storage.append_event`` and
    # ``meeting_scribe.runtime.ephemeral.record_ephemeral_event``)
    # If a meeting is both ephemeral AND has a journal on disk (legacy
    # mixed state) the journal wins, since durable always trumps the
    # ring buffer.
    journal_path = meeting_dir / "journal.jsonl"
    events: list[dict] = []
    corrections: dict[str, str] = {}  # segment_id → speaker_name
    if journal_path.exists():
        for line in journal_path.open():
            line = line.strip()
            if not line:
                continue
            with suppress(Exception):
                entry = _json.loads(line)
                if entry.get("type") == "speaker_correction":
                    corrections[entry["segment_id"]] = entry["speaker_name"]
                else:
                    events.append(entry)
    else:
        # Privacy Mode fallback - read from the in-memory ring buffer
        # populated by storage.Storage.append_event. The buffer
        # contains the same wire shape as the journal would, so the
        # dedup + correction-apply machinery below works unchanged.
        from meeting_scribe.runtime.ephemeral import (
            get_ephemeral_events,
            is_ephemeral,
        )

        if is_ephemeral(meeting_id):
            events = get_ephemeral_events(meeting_id)

    # Deduplicate by segment_id via the shared translation-preserving
    # helper. See ``prefer_event`` for the tie-breaking contract.
    best: dict[str, dict] = {}
    for event in events:
        sid = event.get("segment_id")
        if not sid or not event.get("is_final") or not event.get("text"):
            continue
        existing = best.get(sid)
        best[sid] = event if existing is None else prefer_event(existing, event)

    for sid, event in best.items():
        if sid in corrections:
            new_name = corrections[sid]
            speakers = event.get("speakers", [])
            if speakers:
                speakers[0]["identity"] = new_name
                speakers[0]["display_name"] = new_name
            else:
                event["speakers"] = [
                    {"identity": new_name, "display_name": new_name, "cluster_id": 0}
                ]

    deduped = sorted(best.values(), key=lambda e: e.get("start_ms", 0))

    # Redact at the output boundary (the journal on disk stays raw): couple the
    # source and translation so a banned term caught in either language is never
    # served untranslated in the other. Same filter the live broadcast applies.
    from meeting_scribe import content_filter

    deduped = [content_filter.redact_event(e) for e in deduped]

    result["events"] = deduped
    result["total_events"] = len(deduped)

    # Phase B progress sidecar - drives the inline finalize banner on
    # the detail view. Either an in-flight snapshot (with eta_seconds)
    # or a failure-terminal state awaiting Reprocess / Dismiss. Absent
    # when the meeting has fully finalized.
    try:
        result["phase_b_progress"] = state.storage.read_phase_b_progress(meeting_id)
    except Exception:
        result["phase_b_progress"] = None

    return JSONResponse(result)


@router.get("/api/meetings/{meeting_id}/versions")
async def list_meeting_versions(meeting_id: str) -> JSONResponse:
    """List snapshot versions for a meeting (newest first).

    Each reprocess auto-snapshots the prior journal/summary/timeline/
    speakers under ``meetings/{id}/versions/`` so two runs can be
    compared. Returns the manifest for each snapshot.
    """
    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir or not meeting_dir.exists():
        return JSONResponse({"error": "Meeting not found"}, status_code=404)
    from meeting_scribe.versions import list_versions

    return JSONResponse({"meeting_id": meeting_id, "versions": list_versions(meeting_dir)})


@router.get("/api/meetings/{meeting_id}/versions/diff")
async def diff_meeting_versions(
    meeting_id: str,
    baseline: str | None = None,
    compare: str | None = None,
) -> JSONResponse:
    """Diff two versions (or the latest snapshot vs current state).

    ``baseline`` and ``compare`` are version directory names (from
    ``GET /versions``). Either omitted: ``baseline`` defaults to the
    most recent snapshot, ``compare`` defaults to the current state.
    Returns per-dimension verdicts (better/worse/same) so the caller
    can grade whether a code/model change improved transcription quality.
    """
    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir or not meeting_dir.exists():
        return JSONResponse({"error": "Meeting not found"}, status_code=404)
    from meeting_scribe.versions import (
        diff_versions,
        list_versions,
        metrics_for_current,
        metrics_for_version,
    )

    snaps = list_versions(meeting_dir)
    if not snaps and baseline is None:
        return JSONResponse(
            {"error": "No snapshots yet - run reprocess first"},
            status_code=404,
        )

    if baseline is None:
        baseline = snaps[0]["name"]
    base_metrics = metrics_for_version(meeting_dir, baseline)

    if compare is None:
        cmp_metrics = metrics_for_current(meeting_dir)
        cmp_label = "(current)"
    else:
        cmp_metrics = metrics_for_version(meeting_dir, compare)
        cmp_label = compare

    diff = diff_versions(base_metrics, cmp_metrics)
    return JSONResponse(
        {
            "meeting_id": meeting_id,
            "baseline": baseline,
            "compare": cmp_label,
            "diff": diff,
        }
    )
