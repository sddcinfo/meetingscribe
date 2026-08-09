"""Meeting *resume / cancel / finalize-phase-B* helpers, extracted from
routes/meeting_lifecycle.py.

Holds ``_do_resume_meeting`` (behind POST .../resume), ``_cancel_meeting_locked``
(behind POST /api/meeting/cancel), and ``_finalize_phase_b_inline`` (the
fire-and-forget diarize+summary task spawned by ``_stop_meeting_locked``).
The handlers stay in meeting_lifecycle.py and call the re-exported helpers.
``_persist_exclusive_segments`` (shared, kept in meeting_lifecycle.py) is
reached through ``_ml`` so test patches still intercept.
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import os
import time
from contextlib import suppress
from typing import Any

from fastapi.responses import JSONResponse

from meeting_scribe.endpoints import resolve_diarize_url
from meeting_scribe.models import MeetingMeta, MeetingState
from meeting_scribe.runtime import state
from meeting_scribe.server_support.active_meeting import (
    _clear_active_meeting,
    _persist_active_meeting,
)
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

logger = logging.getLogger("meeting_scribe.routes.meeting_lifecycle")
import meeting_scribe.routes.meeting_lifecycle as _ml

# Upper bound on how long cancel waits for its cancelled background tasks to
# unwind before deleting the meeting dir. Generous enough for a task to honor
# cancellation, short enough that cancel never wedges on a stuck one.
_CANCEL_DRAIN_S = 2.0


async def _do_resume_meeting(meeting_id: str) -> JSONResponse:
    """Inner resume implementation - wrapped for guaranteed JSON error responses."""
    from meeting_scribe.runtime.meeting_loops import (
        _speaker_catchup_loop,
        _speaker_pulse_loop,
    )

    if state.current_meeting and state.current_meeting.state == MeetingState.RECORDING:
        return JSONResponse({"error": "Another meeting is already recording"}, status_code=409)

    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir or not meeting_dir.exists():
        return JSONResponse({"error": "Meeting not found"}, status_code=404)

    meta_path = meeting_dir / "meta.json"
    if not meta_path.exists():
        return JSONResponse({"error": "Meeting metadata not found"}, status_code=404)

    meta_data = _json.loads(meta_path.read_text())
    if meta_data.get("state") not in ("interrupted", "complete"):
        return JSONResponse(
            {"error": f"Cannot resume meeting in state: {meta_data.get('state')}"}, status_code=400
        )

    lp = meta_data.get("language_pair", ["en", "ja"])
    try:
        meta = MeetingMeta(
            meeting_id=meeting_id,
            language_pair=lp if isinstance(lp, list) else ["en", "ja"],
        )
    except Exception as e:
        return JSONResponse(
            {"error": f"Corrupt language_pair in persisted meta: {e}"},
            status_code=400,
        )
    meta.state = MeetingState.RECORDING

    meta_data["state"] = "recording"
    meta_path.write_text(_json.dumps(meta_data, indent=2))

    state.current_meeting = meta
    state.metrics.reset()
    state.metrics.meeting_start = time.monotonic()

    # Resume path: meta restored from disk, transcript file ready,
    # mirror needs the same clear-and-reset hint as a fresh start.
    await _ml._broadcast_json(
        {
            "type": "meeting_started",
            "meeting_id": meta.meeting_id,
            "language_pair": getattr(meta, "language_pair", None),
        }
    )

    if state.asr_backend is not None:
        state.asr_backend.audio_wall_at_start = state.metrics.meeting_start

    from meeting_scribe.storage import AudioWriterProcess

    audio_dir = meeting_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    pcm_path = audio_dir / "recording.pcm"
    writer = AudioWriterProcess(pcm_path, append=True)
    writer.start()
    state.audio_writer = writer
    state.meeting_start_time = time.monotonic()

    speakers_path = meeting_dir / "speakers.json"
    if speakers_path.exists():
        try:
            state.enrollment_store._storage_path = speakers_path
            state.enrollment_store.load()
        except Exception as e:
            logger.warning("Failed to load speaker enrollment for resume: %s", e)

    state.detected_speakers = []
    from meeting_scribe.speaker.verification import SpeakerVerifier

    state.speaker_verifier = SpeakerVerifier(state.enrollment_store)

    meeting_languages = list(meta.language_pair)
    if state.translation_queue is not None:
        state.translation_queue.set_languages(meeting_languages)
    if state.asr_backend is not None:
        state.asr_backend.set_languages(meeting_languages)

    logger.info("Meeting resumed: %s (appending audio)", meeting_id)
    _persist_active_meeting(meeting_id)

    if state._speaker_pulse_task is None or state._speaker_pulse_task.done():
        state._speaker_pulse_task = asyncio.create_task(_speaker_pulse_loop())
    if state._speaker_catchup_task is None or state._speaker_catchup_task.done():
        state._speaker_catchup_task = asyncio.create_task(_speaker_catchup_loop())

    return JSONResponse(
        {
            "meeting_id": meeting_id,
            "state": "recording",
            "resumed": True,
            "language_pair": meta.language_pair,
        }
    )


async def _cancel_meeting_locked() -> JSONResponse:
    """Cancel: stop recording, delete everything, no summary/diarization."""
    if not state.current_meeting:
        return JSONResponse({"error": "No active meeting"}, status_code=400)

    mid = state.current_meeting.meeting_id
    logger.info("Cancelling meeting: %s", mid)

    if state.audio_writer:
        state.audio_writer.close()
        state.audio_writer = None
        state.meeting_start_time = 0.0

    # Close the storage gate BEFORE draining + deleting. Every late event writer
    # (transcript_event._process_event, the furigana task) guards its journal
    # append on ``state.current_meeting``; clearing it now makes any in-flight
    # task no-op instead of appending into the meeting we are about to rmtree.
    state.current_meeting = None
    _clear_active_meeting()

    if state.translation_queue is not None:
        state.translation_queue.bind_meeting(None)
        state.translation_queue.clear_meeting(mid)

    if state._eager_summary_task and not state._eager_summary_task.done():
        state._eager_summary_task.cancel()
        state._eager_summary_task = None
    state._eager_summary_cache = None
    state._eager_summary_event_count = 0

    if state._speaker_pulse_task and not state._speaker_pulse_task.done():
        state._speaker_pulse_task.cancel()
        state._speaker_pulse_task = None
    if state._speaker_catchup_task and not state._speaker_catchup_task.done():
        state._speaker_catchup_task.cancel()
        state._speaker_catchup_task = None
    state._pending_speaker_events.clear()
    state._pending_speaker_timestamps.clear()

    # Cancel AND bounded-drain the background tasks (do not cancel-and-forget):
    # a furigana/post-processing task left running can append to the journal of
    # the meeting dir we are about to delete. Awaiting them (cancelled) here, with
    # the gate already closed above, closes that race. Bounded so a stuck task
    # cannot wedge cancel.
    bg_tasks = [t for t in state._background_tasks if not t.done()]
    for task in bg_tasks:
        task.cancel()
    state._background_tasks.clear()
    if bg_tasks:
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(
                asyncio.gather(*bg_tasks, return_exceptions=True), timeout=_CANCEL_DRAIN_S
            )

    # Drain in-flight ASR submit tasks too: a late submit completes into
    # _process_event, which (gate now closed) no-ops, but draining is cleaner and
    # matches the stop path. The next meeting's start resets the ASR buffer
    # (meeting_start.py), so no buffer reset is needed here.
    _asr_drain = getattr(state.asr_backend, "_drain_inflight_tasks", None)
    if _asr_drain is not None:
        with suppress(Exception):
            await _asr_drain()

    # Release the GPU leases acquired at record start. Cancel discards the
    # meeting (no Phase B), so the GPU is fully free now. Without this the
    # host-global admission stayed held after any cancel, so the next record
    # (or the dev sidecar) was refused with 409 until a process restart. Mirror
    # the stop path: recording lease (gated on background-finalize, suppressing
    # the not-held AssertionError) then the host-global admission (idempotent:
    # release() no-ops when depth is 0).
    if _ml._is_background_finalize_enabled():
        from meeting_scribe.runtime.gpu_lease import gpu_lease as _gpu_lease

        with suppress(AssertionError):
            await _gpu_lease().release_recording()
    from meeting_scribe.runtime.gpu_admission import gpu_admission as _gpu_admission

    await _gpu_admission().release()

    if state.translation_queue:
        for item in list(getattr(state.translation_queue, "_items", [])):
            if not getattr(item, "started", False):
                item.cancelled = True

    if state.slide_job_runner is not None:
        # Quiesce every slide writer (the main pipeline job AND the detached
        # translated-PDF finalizer) BEFORE deleting the tree, so a late slide
        # write cannot recreate files into a just-removed meeting dir.
        with suppress(Exception):
            await state.slide_job_runner.cancel_meeting_tasks(mid)
        state.slide_job_runner.cleanup_meeting(mid)

    import shutil as _cancel_shutil

    meeting_dir = state.storage._meeting_dir(mid)
    if meeting_dir.exists():
        _cancel_shutil.rmtree(meeting_dir)
        logger.info("Cancelled meeting %s - all artifacts deleted", mid)

    await _ml._broadcast_json(
        {
            "type": "meeting_cancelled",
            "meeting_id": mid,
        }
    )

    # Stop the lens sidecar + drop its frames on cancel too (today this path
    # cleared current_meeting silently). Best-effort, mirrors the stop path.
    try:
        from meeting_scribe.glasses_display import (
            ensure_glasses_display_registered,
            wipe_lens_frames,
        )

        wipe_lens_frames(mid)
        await ensure_glasses_display_registered()
    except Exception:
        logger.exception("glasses display reconcile failed at meeting cancel (non-fatal)")

    await asyncio.sleep(0.3)
    for ws in list(state.ws_connections):
        with suppress(Exception):
            await ws.close(1000, "Meeting cancelled")
    state.ws_connections.clear()
    state._client_prefs.clear()
    for ws in list(state._audio_out_clients):
        with suppress(Exception):
            await ws.close(1000, "Meeting cancelled")
    state._audio_out_clients.clear()
    state._audio_out_prefs.clear()

    # state.current_meeting / _clear_active_meeting() were already cleared above
    # (the storage gate close) before the drain + delete.
    # Privacy Mode: the rmtree above already removed the scratch tree (the
    # redirected _meeting_dir); drop the id from the ephemeral registry too.
    from meeting_scribe.runtime.ephemeral import unmark_ephemeral

    unmark_ephemeral(mid)
    return JSONResponse({"status": "cancelled", "meeting_id": mid})


async def _finalize_phase_b_inline(
    *,
    mid: str,
    finalize_t0: float,
    audio_duration_s: float,
    est_seconds: int,
    partial_finalize: bool,
    pending_translation_count: int,
    detected_speakers: list,
    eager_summary_cache: dict | None,
    eager_summary_event_count: int,
    ws_connections: list,
    audio_out_clients: list,
) -> None:
    """Phase B: heavy GPU finalize work running outside the lifecycle lock.

    Called as a fire-and-forget asyncio.Task by ``_stop_meeting_locked``
    when ``SCRIBE_BACKGROUND_FINALIZE=1``. Receives a snapshot of all
    state needed to finalize meeting ``mid`` independent of whatever
    is currently running on ``state.current_meeting``.

    Reads / writes only:
      * ``state.storage`` - singleton, per-mid disk paths
      * ``state.config`` - singleton
      * The captured ``ws_connections`` / ``audio_out_clients`` lists
        (as snapshots - NOT ``state.ws_connections``, which by now
        belongs to a possibly-newer meeting)
      * The ``state.storage`` journal + meta files for the OLD ``mid``

    Emits ``background_finalize_progress`` events broadcast to whatever
    is currently in ``state.ws_connections`` so admin clients (whether
    on the old or a new meeting) can render the corner toast. The
    legacy ``finalize_progress`` event is preserved for steps 3-6 so
    operators flipping the flag don't lose the modal until the
    frontend toast lands.
    """
    from meeting_scribe.summary import (
        _calculate_speaker_stats,
        build_transcript_text,
    )

    meeting_dir = state.storage._meeting_dir(mid)
    journal_path = meeting_dir / "journal.jsonl"
    pcm_path = meeting_dir / "audio" / "recording.pcm"

    # ETA decay schedule per step. Step 7 is the success-terminal
    # broadcast and never writes the sidecar (we clear it instead).
    def _eta_for_step(step: int) -> int:
        decay = {3: 1.0, 4: 0.7, 5: 0.5, 6: 0.25, 7: 0.0}
        return max(0, int(est_seconds * decay.get(step, 0.0))) if step < 7 else 5

    # Track the most recent step + label so the runner wrapper can
    # stamp a failure sidecar without having to thread state through.
    _last_step_label: dict[str, Any] = {"step": 3, "total": 7, "label": ""}
    _phase_b_started_at = time.time()

    async def _bg_progress(step: int, total: int, label: str, **extra: Any) -> None:
        eta_seconds = _eta_for_step(step)
        _last_step_label.update({"step": step, "total": total, "label": label})
        # Persist the sidecar BEFORE broadcasting so a client that
        # receives the WS event and immediately re-fetches
        # /api/meetings/{id} sees the same step/eta value instead of
        # the previous one. Failure of the broadcast or persistence is
        # logged but not fatal - the next tick will overwrite.
        try:
            state.storage.write_phase_b_progress(
                mid,
                step=step,
                total=total,
                label=label,
                eta_seconds=eta_seconds,
                session_uuid=state.session_uuid,
                started_at=_phase_b_started_at,
            )
        except Exception:
            logger.exception("phase_b: progress sidecar write failed mid=%s", mid)
        await _ml._broadcast_json(
            {
                "type": "background_finalize_progress",
                "meeting_id": mid,
                "step": step,
                "total_steps": total,
                "label": label,
                "terminal": False,
                "error": False,
                "eta_seconds": eta_seconds,
                **extra,
            }
        )

    await _bg_progress(3, 7, "Saving speaker data...")
    if detected_speakers:
        state.storage.save_detected_speakers(mid, detected_speakers)
        logger.info("Saved %d detected speakers", len(detected_speakers))

    await _bg_progress(4, 7, "Running full-audio diarization...")

    _n_final_events = 0
    if journal_path.exists():
        for _line in journal_path.read_text().splitlines():
            if not _line.strip():
                continue
            try:
                _ev = _json.loads(_line)
            except Exception:
                continue
            if _ev.get("is_final") and (_ev.get("text") or "").strip():
                _n_final_events += 1

    # Hygiene check on the final journal - if >2% of segments would be
    # dropped from the summary input (romaji-of-Japanese leaks, Hangul-
    # in-JA, source-language-mismatch rejections), force regeneration so
    # the live-recorded draft (which saw the dirty data) doesn't win
    # purely on event-count similarity.
    from meeting_scribe.summary import compute_hygiene_stats

    _hyg_kept, _hyg_dropped = compute_hygiene_stats(meeting_dir)
    _hyg_total = _hyg_kept + _hyg_dropped
    _hygiene_ok = _hyg_total == 0 or (_hyg_dropped / _hyg_total) < 0.02
    if not _hygiene_ok:
        logger.info(
            "phase_b: forcing summary regen - hygiene drops %d/%d (%.1f%%) > 2%% mid=%s",
            _hyg_dropped,
            _hyg_total,
            100.0 * _hyg_dropped / max(1, _hyg_total),
            mid,
        )

    _use_draft = (
        eager_summary_cache is not None
        and eager_summary_event_count > 0
        and _n_final_events > 0
        and (_n_final_events - eager_summary_event_count) / eager_summary_event_count <= 0.20
        and _hygiene_ok
    )

    _summary_attempt_id: int = 0
    _partial_extra: dict[str, Any] = (
        {"partial": True, "pending_translation_count": pending_translation_count}
        if partial_finalize
        else {}
    )
    _parallel_summary_task: asyncio.Task | None = None
    if not _use_draft:
        from meeting_scribe.summary import generate_summary as _gen_summary

        _summary_attempt_id = next_attempt_id(meeting_dir)
        write_status(
            meeting_dir,
            SummaryStatus.GENERATING,
            attempt_id=_summary_attempt_id,
            journal_path=journal_path,
            extra=_partial_extra,
        )

        async def _parallel_summary():
            return await _gen_summary(
                meeting_dir,
                vllm_url=state.config.translate_vllm_url,
            )

        _parallel_summary_task = asyncio.create_task(_parallel_summary())

    if journal_path.exists() and pcm_path.exists():
        try:
            from meeting_scribe.pipeline.diarize import _diarize_full_audio
            from meeting_scribe.pipeline.quality import _audio_quality_report
            from meeting_scribe.pipeline.speaker_attach import _attach_speakers_to_events
            from meeting_scribe.runtime.gpu_lease import _Preempted, gpu_lease

            events_by_sid: dict[str, dict] = {}
            for line in journal_path.read_text().splitlines():
                if not line.strip():
                    continue
                try:
                    event = _json.loads(line)
                except Exception:
                    continue
                if event.get("type") == "speaker_correction":
                    continue
                if not event.get("is_final") or not event.get("text"):
                    continue
                sid = event.get("segment_id")
                if not sid:
                    continue
                existing = events_by_sid.get(sid)
                events_by_sid[sid] = event if existing is None else prefer_event(existing, event)

            if events_by_sid:
                _fast_mode = os.environ.get("SCRIBE_FINALIZE_DIARIZE_FAST", "shadow").lower()
                if _fast_mode not in ("off", "shadow", "on"):
                    _fast_mode = "off"

                logger.info(
                    "Stop: diarize_fast_mode=%s, %d events (%.0fMB audio)",
                    _fast_mode,
                    len(events_by_sid),
                    pcm_path.stat().st_size / 1024 / 1024,
                )

                from meeting_scribe.pipeline.diarize_consolidate import (
                    compare_diarize_results,
                    consolidate_from_events,
                )

                fast_segments: list = []
                if _fast_mode in ("shadow", "on"):
                    fast_segments = consolidate_from_events(events_by_sid)

                diarize_segments: list = []
                diarize_exclusive: list = []
                if _fast_mode == "on" and fast_segments:
                    diarize_segments = fast_segments
                    logger.info(
                        "finalize.step=fast_diarize meeting=%s segments=%d (skipped full-pass)",
                        mid,
                        len(fast_segments),
                    )
                else:
                    pcm_data = pcm_path.read_bytes()
                    quality = _audio_quality_report(pcm_data)
                    if not quality["usable"]:
                        logger.warning(
                            "Stop finalize: audio is %.1f%% zero-filled - diarization quality limited",
                            quality["zero_fill_pct"],
                        )
                    _diarize_t0 = time.monotonic()
                    # Operator-supplied speaker-count hint (PATCH
                    # /api/meetings/{id} sets ``meta.expected_speakers``).
                    # When set, the cross-chunk merger's forced-absorb
                    # collapses extra clusters into the N largest by
                    # embedding similarity. The pyannote min/max stay at
                    # 2..8 - passing min=max=N hard-constrains the
                    # diarizer and worsens output when the hint is off.
                    _meta = state.storage._read_meta(mid)
                    _hint = (
                        _meta.expected_speakers
                        if _meta and _meta.expected_speakers and 1 <= _meta.expected_speakers <= 12
                        else None
                    )
                    # Wrap the heavy GPU call in the lease so a Start
                    # mid-flight preempts it. On _Preempted we retry -
                    # diarize is restartable from scratch (PCM on disk
                    # is unchanged).
                    diarize_attempt = 0
                    diarize_result = None
                    while diarize_result is None:
                        diarize_attempt += 1

                        async def _do_diarize(_alloc, _hint=_hint):
                            return await _diarize_full_audio(
                                pcm_data,
                                (resolve_diarize_url() or state.config.diarize_url),
                                max_speakers=8,
                                min_speakers=2,
                                expected_speakers=_hint,
                            )

                        try:
                            diarize_result = await gpu_lease().run_phase_b_call(
                                _do_diarize, backend="diarize"
                            )
                        except _Preempted:
                            logger.info(
                                "phase_b: diarize preempted by recording (attempt %d) mid=%s",
                                diarize_attempt,
                                mid,
                            )
                            await _bg_progress(
                                4,
                                7,
                                "Paused for active meeting - diarize will resume...",
                            )
                            if diarize_attempt >= 6:
                                raise RuntimeError(
                                    f"diarize preempted {diarize_attempt} times"
                                ) from None
                            await asyncio.sleep(min(2 ** (diarize_attempt - 1), 30))
                        except RuntimeError as e:
                            # No backend registered (lifespan didn't wire
                            # it up - e.g., tests). Fall back to direct
                            # call without preemption.
                            if "no backend registered" not in str(e):
                                raise
                            diarize_result = await _diarize_full_audio(
                                pcm_data,
                                (resolve_diarize_url() or state.config.diarize_url),
                                max_speakers=8,
                                min_speakers=2,
                                expected_speakers=_hint,
                            )
                    diarize_segments = diarize_result.segments
                    diarize_exclusive = diarize_result.exclusive_segments
                    logger.info(
                        "finalize.step=full_diarize meeting=%s took=%.1fs segments=%d exclusive=%d",
                        mid,
                        time.monotonic() - _diarize_t0,
                        len(diarize_segments),
                        len(diarize_exclusive),
                    )

                    if _fast_mode == "shadow" and fast_segments:
                        cmp = compare_diarize_results(fast_segments, diarize_segments)
                        logger.info(
                            "finalize.diarize.shadow meeting=%s "
                            "full_speakers=%s fast_speakers=%s "
                            "full_segments=%s fast_segments=%s "
                            "segment_disagree_rate=%s",
                            mid,
                            cmp["full_speakers"],
                            cmp["fast_speakers"],
                            cmp["full_segments"],
                            cmp["fast_segments"],
                            cmp["segment_disagree_rate"],
                        )
                if diarize_segments or diarize_exclusive:
                    events_list = list(events_by_sid.values())
                    _attach_t0 = time.monotonic()
                    _attach_speakers_to_events(
                        events_list,
                        diarize_segments,
                        exclusive_segments=diarize_exclusive,
                    )
                    _ml._persist_exclusive_segments(meeting_dir, diarize_exclusive)
                    logger.info(
                        "finalize.step=speaker_attach meeting=%s took=%.1fs events=%d",
                        mid,
                        time.monotonic() - _attach_t0,
                        len(events_list),
                    )
                    with journal_path.open("a") as f:
                        for event_dict in events_list:
                            if not event_dict.get("speakers"):
                                continue
                            event_dict["revision"] = (event_dict.get("revision", 0) or 0) + 1
                            f.write(_json.dumps(event_dict, ensure_ascii=False) + "\n")
                    unique = len({s["cluster_id"] for s in (diarize_segments or diarize_exclusive)})
                    logger.info(
                        "Stop diarization: %d standard / %d exclusive segments, "
                        "%d unique global speakers",
                        len(diarize_segments),
                        len(diarize_exclusive),
                        unique,
                    )
                else:
                    logger.warning("Stop: full-audio diarization returned no segments")
        except Exception as e:
            logger.exception("Stop-time diarization failed: %s", e)

    if journal_path.exists():
        _generate_speaker_data(meeting_dir, journal_path, _json)

    await _bg_progress(5, 7, "Generating timeline...")
    _timeline_t0 = time.monotonic()
    _generate_timeline(mid)
    logger.info(
        "finalize.step=timeline meeting=%s took=%.1fs",
        mid,
        time.monotonic() - _timeline_t0,
    )

    await _bg_progress(6, 7, "Generating meeting summary...")
    _summary_t0 = time.monotonic()
    summary: dict[str, Any] = {}
    if _use_draft:
        summary = eager_summary_cache or {}
        try:
            events, _ = build_transcript_text(meeting_dir)
            speakers_path = meeting_dir / "detected_speakers.json"
            speakers: list[dict] = []
            if speakers_path.exists():
                with suppress(Exception):
                    speakers = _json.loads(speakers_path.read_text())
            speaker_stats = _calculate_speaker_stats(events, speakers)
            duration_ms = max(e.get("end_ms", 0) for e in events) if events else 0
            languages = set(e.get("language", "unknown") for e in events)
            summary["speaker_stats"] = speaker_stats
            summary["metadata"].update(
                {
                    "meeting_id": mid,
                    "duration_min": round(duration_ms / 60000, 1),
                    "num_segments": len(events),
                    "num_speakers": len(speaker_stats),
                    "languages": sorted(languages - {"unknown"}),
                    "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "is_draft": False,
                    "promoted_from_draft": True,
                }
            )
            summary_path = meeting_dir / "summary.json"
            summary_path.write_text(_json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
            logger.info("Eager summary: promoted draft to final (%d events)", len(events))
            _promote_attempt = next_attempt_id(meeting_dir)
            write_status(
                meeting_dir,
                SummaryStatus.COMPLETE,
                attempt_id=_promote_attempt,
                journal_path=journal_path,
                extra=_partial_extra,
            )
        except Exception as e:
            logger.warning("Failed to promote draft summary, regenerating: %s", e)
            _use_draft = False

    if not _use_draft:
        if _summary_attempt_id == 0:
            _summary_attempt_id = next_attempt_id(meeting_dir)
            write_status(
                meeting_dir,
                SummaryStatus.GENERATING,
                attempt_id=_summary_attempt_id,
                journal_path=journal_path,
                extra=_partial_extra,
            )
        try:
            if _parallel_summary_task:
                summary = await _parallel_summary_task
            else:
                from meeting_scribe.summary import generate_summary

                summary = await generate_summary(
                    meeting_dir,
                    vllm_url=state.config.translate_vllm_url,
                )
            if isinstance(summary, dict) and "error" in summary:
                raise RuntimeError(summary["error"])
            logger.info(
                "Meeting summary generated: %d topics, %d action items",
                len(summary.get("topics", [])),
                len(summary.get("action_items", [])),
            )
            write_status(
                meeting_dir,
                SummaryStatus.COMPLETE,
                attempt_id=_summary_attempt_id,
                journal_path=journal_path,
                extra=_partial_extra,
            )
        except Exception as e:
            code = classify_summary_error(e)
            logger.warning(
                "summary failed meeting=%s error_code=%s attempt=%d",
                mid,
                code.value,
                _summary_attempt_id,
            )
            logger.debug("summary failure detail meeting=%s exc=%r", mid, e)
            write_status(
                meeting_dir,
                SummaryStatus.ERROR,
                attempt_id=_summary_attempt_id,
                journal_path=journal_path,
                error_code=code,
                extra=_partial_extra,
            )
            summary = {"error_code": code.value}
    logger.info(
        "finalize.step=summary meeting=%s took=%.1fs",
        mid,
        time.monotonic() - _summary_t0,
    )

    # Phase A may have already transitioned us to FINALIZING (so the
    # meetings list shows progress immediately). Skip the redundant
    # transition if we're already there - RECORDING → FINALIZING is
    # the only legal precursor to FINALIZING, so an idempotent guard
    # keeps the state machine happy.
    try:
        current_meta = state.storage._read_meta(mid)
        if current_meta and current_meta.state == MeetingState.RECORDING:
            state.storage.transition_state(mid, MeetingState.FINALIZING)
        state.storage.transition_state(mid, MeetingState.COMPLETE)
    except Exception as e:
        logger.warning("Stop transition error: %s", e)
    logger.info(
        "finalize.phase_b.total meeting=%s took=%.1fs",
        mid,
        time.monotonic() - finalize_t0,
    )

    # Success terminal: drop the progress sidecar before broadcasting so
    # any client that re-fetches /api/meetings/{id} after seeing the
    # terminal event finds no in-flight phase_b_progress.
    try:
        state.storage.clear_phase_b_progress(mid)
    except Exception:
        logger.exception("phase_b: success sidecar clear failed mid=%s", mid)

    # Terminal progress event so the frontend toast can flip to "Done".
    await _ml._broadcast_json(
        {
            "type": "background_finalize_progress",
            "meeting_id": mid,
            "step": 7,
            "total_steps": 7,
            "label": "Done!",
            "terminal": True,
            "error": False,
            "summary": summary,
        }
    )
    await _ml._broadcast_json(
        {
            "type": "meeting_stopped",
            "meeting_id": mid,
            "reason": "user_stop",
        }
    )

    # Close the OLD WS sockets we snapshotted in Phase A. Anything in
    # state.ws_connections by now belongs to the new meeting. Wrap in
    # list() to satisfy the test_preflight_set_iteration_safe regex
    # (defensive even though the parameter is already a list).
    for ws in list(ws_connections):
        with suppress(Exception):
            await ws.close(1000, "Meeting ended")
    for ws in list(audio_out_clients):
        with suppress(Exception):
            await ws.close(1000, "Meeting ended")
    logger.info("Meeting stopped (background): %s", mid)
