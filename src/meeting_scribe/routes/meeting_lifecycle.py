"""Meeting lifecycle endpoints - start / stop / cancel / resume / finalize / reprocess.

Seven routes that mutate the active recording state. All
start/stop/cancel paths run under the singleton lifecycle lock
(``server_support.lifecycle_lock._get_meeting_lifecycle_lock``) so
a UI double-click or browser retry can't race two handlers through
the "create new meeting + open audio writer" path.

Several helpers still live in ``server.py`` for now -
``_speaker_pulse_loop``, ``_speaker_catchup_loop``,
``_eager_summary_loop``,
``_generate_speaker_data``, ``_generate_timeline``. The handlers
lazy-import them at call time so this module loads without an
import cycle through ``meeting_scribe.server``. Once those move out
of ``server.py`` the lazy imports get rewritten as top-level imports.
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
from contextlib import suppress

import fastapi
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from meeting_scribe.endpoints import resolve_diarize_url
from meeting_scribe.runtime import state
from meeting_scribe.server_support.broadcast import _broadcast_json
from meeting_scribe.server_support.lifecycle_lock import _get_meeting_lifecycle_lock
from meeting_scribe.server_support.meeting_artifacts import (
    _generate_speaker_data,
    _generate_timeline,
    prefer_event,
)
from meeting_scribe.server_support.safe_paths import _safe_meeting_dir
from meeting_scribe.server_support.summary_status import (
    SummaryStatus,
    classify_summary_error,
    next_attempt_id,
    write_status,
)

logger = logging.getLogger(__name__)

router = APIRouter()


# Track in-flight Phase B background tasks, keyed by meeting_id.
# Phase A inserts on spawn; the task's done_callback removes it.
# Used by the CLI ``meeting-scribe finalize status`` to enumerate
# what's running.
_phase_b_tasks: dict[str, asyncio.Task] = {}


def _persist_exclusive_segments(meeting_dir, exclusive_segments: list[dict]) -> None:
    """Write the raw community-1 exclusive timeline as a JSON artifact.

    Lives at ``<meeting_dir>/speaker_lanes_exclusive.json`` parallel to
    the existing ``speaker_lanes.json`` (which is event-aligned).  This
    artifact is the frame-level single-speaker timeline straight from
    pyannote 4.x ``DiarizeOutput.exclusive_speaker_diarization`` -
    cluster ids match the merged-global numbering used in the standard
    diarize pipeline.

    Additive on the artifact set; UI consumers ignore unknown files.
    """
    if not exclusive_segments:
        return
    path = meeting_dir / "speaker_lanes_exclusive.json"
    body = {
        "schema_version": 1,
        "segments": [
            {
                "start_ms": s["start_ms"],
                "end_ms": s["end_ms"],
                "cluster_id": s["cluster_id"],
            }
            for s in exclusive_segments
        ],
    }
    path.write_text(_json.dumps(body, indent=2))
    logger.info(
        "Wrote speaker_lanes_exclusive.json: %d frame-level segments",
        len(exclusive_segments),
    )


@router.post("/api/meeting/start")
async def start_meeting(request: fastapi.Request) -> JSONResponse:
    """Start a new meeting, or return the current one if already recording.

    GATED ON DEEP BACKEND HEALTH: refuses to start if ASR, Translation, or
    Diarization can't actually serve a real request. This prevents the
    "I started the meeting but nothing was translated" failure mode
    where status lied about backend readiness.

    SERIALIZED: all concurrent start/stop calls go through a single
    asyncio.Lock. Without this, a UI double-click or browser retry
    races through the "create new meeting + open audio writer" path
    and leaves one meeting orphaned with a dangling writer.
    """
    from meeting_scribe.runtime.gpu_admission import gpu_admission

    async with _get_meeting_lifecycle_lock():
        adm = gpu_admission()
        held_before = adm.held
        try:
            return await _start_meeting_locked(request)
        except Exception:
            # Start acquired the host-global GPU admission early (before any
            # meeting artifact exists) but never reached the recording state.
            # Release the lease this call took so a later Start/Resume (or the
            # dev sidecar) is not blocked by a lease nothing holds; same
            # contract as resume_meeting's failure path below. AdmissionRefused
            # returns a 409 without raising, so it never lands here.
            if adm.held and not held_before:
                with suppress(Exception):
                    await adm.release()
            raise


@router.post("/api/meetings/{meeting_id}/resume")
async def resume_meeting(meeting_id: str) -> JSONResponse:
    """Resume an interrupted meeting - continue recording into the same meeting."""
    # Resume re-enters recording, so it takes the host-global GPU admission
    # like Start (A0) and the matching Stop releases it. A dev sidecar is
    # refused while prod records.
    from meeting_scribe.runtime.gpu_admission import AdmissionRefused, gpu_admission

    try:
        await gpu_admission().acquire("record")
    except AdmissionRefused:
        return JSONResponse(
            {
                "error": "gpu_busy",
                "message": (
                    "The shared GPU is in use by the production instance. "
                    "Resume can run once it is idle."
                ),
            },
            status_code=409,
        )
    try:
        # Resume re-enters recording (mutates state.current_meeting, opens the
        # audio writer), so it must serialize against Start/Stop through the
        # same lifecycle lock. Without it a Start racing a Resume both pass the
        # "already recording" check and leave a dangling writer.
        async with _get_meeting_lifecycle_lock():
            return await _do_resume_meeting(meeting_id)
    except Exception as e:
        logger.exception("Resume failed for %s", meeting_id)
        # Resume never entered recording; release the admission we took so a
        # later Start/Resume (or the dev sidecar) is not blocked.
        await gpu_admission().release()
        return JSONResponse(
            {"error": f"Resume failed: {type(e).__name__}: {e}"},
            status_code=500,
        )


@router.post("/api/meetings/{meeting_id}/finalize")
async def finalize_meeting(
    meeting_id: str,
    force: bool = False,
    expected_speakers: int | None = None,
) -> JSONResponse:
    """Finalize/reprocess a meeting - generate timeline, speakers, summary.

    Runs full-audio diarization on the recording so speaker separation
    works even when the live streaming path didn't produce results. The
    new diarization cluster_ids are written back to the journal as new
    revisions so subsequent reads dedup to the diarized version.
    """
    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir or not meeting_dir.exists():
        return JSONResponse({"error": "Meeting not found"}, status_code=404)

    meta_path = meeting_dir / "meta.json"
    if not meta_path.exists():
        return JSONResponse({"error": "Meeting metadata missing"}, status_code=404)
    meta = _json.loads(meta_path.read_text())

    journal_path = meeting_dir / "journal.jsonl"
    pcm_path = meeting_dir / "audio" / "recording.pcm"

    diarize_info = {"ran": False, "segments": 0, "unique_speakers": 0}
    audio_quality = None
    if journal_path.exists() and pcm_path.exists():
        try:
            from meeting_scribe.pipeline.diarize import _diarize_full_audio
            from meeting_scribe.pipeline.quality import _audio_quality_report
            from meeting_scribe.pipeline.speaker_attach import (
                _attach_speakers_to_events,
            )

            events_by_sid: dict[str, dict] = {}
            corrections: dict[str, str] = {}
            for line in journal_path.read_text().splitlines():
                if not line.strip():
                    continue
                try:
                    e = _json.loads(line)
                except Exception:
                    continue
                if e.get("type") == "speaker_correction":
                    corrections[e.get("segment_id", "")] = e.get("speaker_name", "")
                    continue
                if not e.get("is_final") or not e.get("text"):
                    continue
                sid = e.get("segment_id")
                if not sid:
                    continue
                existing = events_by_sid.get(sid)
                events_by_sid[sid] = e if existing is None else prefer_event(existing, e)

            if events_by_sid:
                logger.info(
                    "Finalize: running full-audio diarization on %d events (%.0fMB audio)",
                    len(events_by_sid),
                    pcm_path.stat().st_size / 1024 / 1024,
                )
                pcm_data = pcm_path.read_bytes()
                audio_quality = _audio_quality_report(pcm_data)
                if not audio_quality["usable"]:
                    logger.warning(
                        "Finalize: audio is %0.1f%% zero-filled "
                        "(longest gap %dms) - diarization quality will be poor.",
                        audio_quality["zero_fill_pct"],
                        audio_quality["longest_zero_run_ms"],
                    )
                if expected_speakers is not None and 1 <= expected_speakers <= 12:
                    diar_min = expected_speakers
                    diar_max = expected_speakers
                    expected_for_merge = expected_speakers
                    logger.info(
                        "Finalize: pinning diarization to %d speakers (caller hint)",
                        expected_speakers,
                    )
                else:
                    diar_min = 2
                    diar_max = 8
                    expected_for_merge = None

                diarize_result = await _diarize_full_audio(
                    pcm_data,
                    (resolve_diarize_url() or state.config.diarize_url),
                    max_speakers=diar_max,
                    min_speakers=diar_min,
                    expected_speakers=expected_for_merge,
                )

                if diarize_result:
                    events_list = list(events_by_sid.values())
                    _attach_speakers_to_events(
                        events_list,
                        diarize_result.segments,
                        exclusive_segments=diarize_result.exclusive_segments,
                    )

                    # Persist the raw exclusive timeline alongside the
                    # standard diarization outputs. Additive on the
                    # artifact set; UI consumers ignore unknown files.
                    # See plans/2026-Q3-followups.md C2 for the rationale.
                    _persist_exclusive_segments(meeting_dir, diarize_result.exclusive_segments)

                    with journal_path.open("a") as f:
                        for event in events_list:
                            if not event.get("speakers"):
                                continue
                            new_revision = (event.get("revision", 0) or 0) + 1
                            event["revision"] = new_revision
                            f.write(_json.dumps(event, ensure_ascii=False) + "\n")

                    unique = len({s["cluster_id"] for s in diarize_result.segments})
                    diarize_info = {
                        "ran": True,
                        "segments": len(diarize_result.segments),
                        "exclusive_segments": len(diarize_result.exclusive_segments),
                        "unique_speakers": unique,
                    }
                    logger.info(
                        "Finalize diarization: %d standard / %d exclusive segments, "
                        "%d unique global speakers",
                        len(diarize_result.segments),
                        len(diarize_result.exclusive_segments),
                        unique,
                    )
                else:
                    logger.warning("Finalize: diarization returned no segments")
        except Exception as e:
            logger.exception("Finalize diarization failed: %s", e)

    if journal_path.exists():
        _generate_speaker_data(
            meeting_dir,
            journal_path,
            _json,
            expected_speakers=expected_speakers,
        )

        if diarize_info.get("ran") and diarize_info.get("unique_speakers", 0) > 0:
            try:
                _ds_raw = (meeting_dir / "detected_speakers.json").read_text()
                _ds = _json.loads(_ds_raw)
                diarize_count = diarize_info["unique_speakers"]
                detected_count = len(_ds)
                if detected_count < diarize_count:
                    lost = diarize_count - detected_count
                    logger.warning(
                        "finalize: diarize found %d unique speakers but "
                        "only %d made it into state.detected_speakers.json "
                        "(%d lost). Lost speakers live in ASR gaps - "
                        "run /api/meetings/%s/reprocess to recover them.",
                        diarize_count,
                        detected_count,
                        lost,
                        meeting_id,
                    )
                    diarize_info["lost_in_asr_gap"] = lost
            except Exception:
                pass

    timeline_path = meeting_dir / "timeline.json"
    _generate_timeline(meeting_id)

    summary_path = meeting_dir / "summary.json"
    summary = {}
    if (not summary_path.exists() or force) and journal_path.exists():
        attempt_id = next_attempt_id(meeting_dir)
        write_status(
            meeting_dir,
            SummaryStatus.GENERATING,
            attempt_id=attempt_id,
            journal_path=journal_path,
        )
        try:
            from meeting_scribe.summary import generate_summary

            summary = await generate_summary(meeting_dir, vllm_url=state.config.translate_vllm_url)
            if isinstance(summary, dict) and "error" in summary:
                raise RuntimeError(summary["error"])
            write_status(
                meeting_dir,
                SummaryStatus.COMPLETE,
                attempt_id=attempt_id,
                journal_path=journal_path,
            )
        except Exception as e:
            code = classify_summary_error(e)
            logger.warning(
                "summary failed meeting=%s error_code=%s attempt=%d",
                meeting_id,
                code.value,
                attempt_id,
            )
            logger.debug("summary failure detail meeting=%s exc=%r", meeting_id, e)
            write_status(
                meeting_dir,
                SummaryStatus.ERROR,
                attempt_id=attempt_id,
                journal_path=journal_path,
                error_code=code,
            )
            summary = {"error_code": code.value}

    meta["state"] = "complete"
    meta_path.write_text(_json.dumps(meta, indent=2))

    return JSONResponse(
        {
            "status": "finalized",
            "meeting_id": meeting_id,
            "has_timeline": timeline_path.exists(),
            "has_summary": "error" not in summary,
            "has_speakers": (meeting_dir / "detected_speakers.json").exists(),
            "diarization": diarize_info,
            "audio_quality": audio_quality,
        }
    )


@router.post("/api/meetings/{meeting_id}/reprocess")
async def reprocess_meeting_endpoint(
    meeting_id: str,
    expected_speakers: int | None = None,
) -> JSONResponse:
    """Full reprocess - re-run ASR + translation + diarization on raw audio."""
    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir or not meeting_dir.exists():
        return JSONResponse({"error": "Meeting not found"}, status_code=404)

    pcm_path = meeting_dir / "audio" / "recording.pcm"
    if not pcm_path.exists():
        return JSONResponse({"error": "No audio recording found"}, status_code=404)

    meta_path = meeting_dir / "meta.json"
    language_pair = ("en", "ja")
    if meta_path.exists():
        meta = _json.loads(meta_path.read_text())
        lp = meta.get("language_pair", ["en", "ja"])
        language_pair = (lp[0], lp[1]) if isinstance(lp, list) and len(lp) == 2 else ("en", "ja")

    from meeting_scribe.reprocess import reprocess_meeting
    from meeting_scribe.runtime.gpu_admission import AdmissionRefused, gpu_admission

    # Coarse GPU admission (A0): a dev sidecar defers to a live prod meeting;
    # prod acquires immediately. The per-backend-client layer enforces the
    # same lease mid-call, so this is fast-fail on top of that guarantee.
    try:
        async with gpu_admission().session("reprocess"):
            result = await reprocess_meeting(
                meeting_dir,
                state.storage,
                asr_url=state.config.asr_vllm_url,
                translate_url=state.config.translate_vllm_url,
                diarize_url=(resolve_diarize_url() or state.config.diarize_url),
                language_pair=language_pair,
                expected_speakers=expected_speakers,
            )
    except AdmissionRefused:
        return JSONResponse(
            {
                "error": "gpu_busy",
                "message": (
                    "The shared GPU is in use by the production instance. "
                    "Reprocess can run once it is idle."
                ),
            },
            status_code=409,
        )

    if "error" in result:
        return JSONResponse(result, status_code=400)

    # Reprocess succeeded - drop any leftover failure-terminal sidecar
    # from the original finalize attempt so the meeting-detail banner
    # stops shouting at the operator.
    with suppress(Exception):
        state.storage.clear_phase_b_progress(meeting_id)

    return JSONResponse(
        {
            "status": "reprocessed",
            "meeting_id": meeting_id,
            **result,
        }
    )


@router.post("/api/meetings/{meeting_id}/finalize/dismiss")
async def dismiss_finalize_failure(meeting_id: str) -> JSONResponse:
    """Operator escape hatch for a stuck failure-terminal sidecar.

    Drops the Phase B failure sidecar without retrying. Broadcasts a
    synthetic terminal event so any open toast / banner clears. Use this
    when an operator has decided the failure is not worth a reprocess
    (e.g. the meeting was a test, or the audio is corrupt).
    """
    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir or not meeting_dir.exists():
        return JSONResponse({"error": "Meeting not found"}, status_code=404)

    with suppress(Exception):
        state.storage.clear_phase_b_progress(meeting_id)
    with suppress(Exception):
        await _broadcast_json(
            {
                "type": "background_finalize_progress",
                "meeting_id": meeting_id,
                "step": 7,
                "total_steps": 7,
                "label": "Dismissed",
                "terminal": True,
                "error": False,
                "dismissed": True,
            }
        )
    return JSONResponse({"status": "dismissed", "meeting_id": meeting_id})


@router.post("/api/meeting/cancel")
async def cancel_meeting() -> JSONResponse:
    """Cancel the current meeting - discard all artifacts without finalization."""
    async with _get_meeting_lifecycle_lock():
        return await _cancel_meeting_locked()


@router.post("/api/meeting/stop")
async def stop_meeting(preserve_empty: bool = False) -> JSONResponse:
    """Stop the current meeting (serialized via the lifecycle lock)."""
    async with _get_meeting_lifecycle_lock():
        return await _stop_meeting_locked(preserve_empty)


# ── Lifecycle helper bodies (extracted to sibling modules) ──────────────
# The large start/stop/cancel/resume/finalize-phase-B bodies were lifted
# into meeting_start.py / meeting_stop.py / meeting_finalize.py to keep this
# router module under the size ceiling. They are re-exported here so the
# @router handlers above keep calling them by their original names and
# every test patch surface (e.g. meeting_lifecycle._start_meeting_locked,
# ._stop_meeting_locked, ._finalize_phase_b_inline) is unchanged. The
# sibling modules reach back to _phase_b_tasks / _persist_exclusive_segments
# and each other through ``import meeting_scribe.routes.meeting_lifecycle as _ml``.
from meeting_scribe.routes.meeting_finalize import (  # noqa: F401
    _cancel_meeting_locked,
    _do_resume_meeting,
    _finalize_phase_b_inline,
)
from meeting_scribe.routes.meeting_start import (  # noqa: F401
    _is_background_finalize_enabled,
    _meeting_start_preflight,
    _start_meeting_locked,
)
from meeting_scribe.routes.meeting_stop import _stop_meeting_locked
