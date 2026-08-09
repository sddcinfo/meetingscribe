"""Meeting *stop* path helper, extracted from routes/meeting_lifecycle.py.

Holds ``_stop_meeting_locked`` - the body behind ``POST /api/meeting/stop``
(the handler stays in meeting_lifecycle.py and calls the re-exported
helper). Cross-module patch points + shared module state
(``_finalize_phase_b_inline``, ``_persist_exclusive_segments``,
``_phase_b_tasks``) are reached through ``_ml`` (the meeting_lifecycle
module) so test patches on those names still intercept.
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
from meeting_scribe.models import MeetingState
from meeting_scribe.runtime import state
from meeting_scribe.server_support.active_meeting import (
    _clear_active_meeting,
)
from meeting_scribe.server_support.meeting_artifacts import (
    _generate_speaker_data,
    _generate_timeline,
    prefer_event,
)
from meeting_scribe.server_support.summary_status import (
    SummaryStatus,
    classify_summary_error,
    next_attempt_id,
    write_status,
)

logger = logging.getLogger("meeting_scribe.routes.meeting_lifecycle")
import meeting_scribe.routes.meeting_lifecycle as _ml

# Stop-time ASR gap honesty lives in a sibling module (keeps this file under the
# line ceiling); re-exported so the call site below and its tests keep resolving
# ``meeting_stop._honor_unresolved_asr_gaps_on_stop``.
from meeting_scribe.routes.meeting_stop_asr_gap import _honor_unresolved_asr_gaps_on_stop


async def _stop_meeting_locked(preserve_empty: bool = False) -> JSONResponse:
    from meeting_scribe.pipeline.transcript_event import _process_event

    if not state.current_meeting:
        return JSONResponse({"error": "No active meeting"}, status_code=400)

    mid = state.current_meeting.meeting_id
    _finalize_t0 = time.monotonic()
    if os.environ.get("SCRIBE_PRESERVE_EMPTY_ON_STOP", "0") == "1":
        preserve_empty = True
    audio_duration_s = state.audio_writer.duration_ms / 1000 if state.audio_writer else 0
    est_seconds = max(10, int(audio_duration_s * 0.3))

    await _ml._broadcast_json(
        {
            "type": "finalize_progress",
            "step": 1,
            "total_steps": 5,
            "label": "Flushing ASR...",
            "eta_seconds": est_seconds,
        }
    )

    _step_t0 = time.monotonic()
    if state.asr_backend:
        async for event in state.asr_backend.flush():
            await _process_event(event)
    logger.info(
        "finalize.step=asr_flush meeting=%s took=%.1fs",
        mid,
        time.monotonic() - _step_t0,
    )

    # Account for any ASR submissions that failed without landing a transcript
    # before we tear the meeting down. Runs while current_meeting is still set so
    # an in-flight replay can still read recording.pcm.
    await _honor_unresolved_asr_gaps_on_stop(mid)

    state.current_meeting = None

    # Tell the lens sidecar the meeting ended so it stops capturing and drops its
    # frames even if the unit lingers a moment before systemd stops it. Common to
    # every exit branch below. Best-effort; the sidecar also clears on the unit
    # stop + the idle reconnect snapshot.
    await _ml._broadcast_json({"type": "meeting_stopped", "meeting_id": mid})
    from meeting_scribe.glasses_display import wipe_lens_frames

    wipe_lens_frames(mid)

    # In-meeting lens watchdog: cancel + await it before the stop reconcile below
    # so the two never race. Common to every exit branch and idempotent (a
    # double-stop finds no handle), so a second stop of the same meeting is safe.
    from meeting_scribe.glasses_display import stop_glasses_watchdog

    await stop_glasses_watchdog()

    # Glasses lens display: stop the sidecar now no meeting is recording.
    # Placed right after the state clear, common to every exit branch below
    # (privacy-mode wipe, normal finalize). Best-effort, mirrors the start hook.
    try:
        from meeting_scribe.glasses_display import ensure_glasses_display_registered

        await ensure_glasses_display_registered()
    except Exception:
        logger.exception("glasses display reconcile failed at meeting stop (non-fatal)")

    if state.slide_job_runner is not None:
        state.slide_job_runner.clear_active_state(mid)

    # ── Privacy Mode: ephemeral stop ────────────────────────────────
    # Audio + journal were never written; every other artifact lives only
    # in the scratch tree. Tear the session down WITHOUT Phase A/B artifact
    # + summary generation (no point spending GPU on a meeting that's about
    # to be discarded), then wipe the scratch tree so nothing survives.
    from meeting_scribe.runtime.ephemeral import is_ephemeral, wipe_meeting

    if is_ephemeral(mid):
        if state.audio_writer:
            with suppress(Exception):
                state.audio_writer.close()
            state.audio_writer = None
        if state.translation_queue:
            state.translation_queue.bind_meeting(None)
            state.translation_queue.clear_meeting(mid)
        if state._eager_summary_task and not state._eager_summary_task.done():
            state._eager_summary_task.cancel()
        for ws in list(state.ws_connections):
            with suppress(Exception):
                await ws.close(1000, "Meeting ended")
        state.ws_connections.clear()
        state._client_prefs.clear()
        for ws in list(state._audio_out_clients):
            with suppress(Exception):
                await ws.close(1000, "Meeting ended")
        state._audio_out_clients.clear()
        state._audio_out_prefs.clear()
        if state._speaker_pulse_task and not state._speaker_pulse_task.done():
            state._speaker_pulse_task.cancel()
            state._speaker_pulse_task = None
        if state._speaker_catchup_task and not state._speaker_catchup_task.done():
            state._speaker_catchup_task.cancel()
            state._speaker_catchup_task = None
        state._pending_speaker_events.clear()
        state._pending_speaker_timestamps.clear()
        for task in list(state._background_tasks):
            if not task.done():
                task.cancel()
        state._background_tasks.clear()
        _clear_active_meeting()
        if _ml._is_background_finalize_enabled():
            from meeting_scribe.runtime.gpu_lease import gpu_lease as _gpu_lease

            with suppress(AssertionError):
                await _gpu_lease().release_recording()
        # Release the host-global GPU admission acquired at record start
        # (A0). Discard means no Phase B, so the GPU is fully free now.
        from meeting_scribe.runtime.gpu_admission import gpu_admission as _gpu_admission

        await _gpu_admission().release()
        wipe_meeting(mid)
        logger.info("Privacy Mode: ephemeral meeting %s stopped + scratch wiped", mid)
        return JSONResponse({"status": "discarded", "meeting_id": mid, "reason": "privacy_mode"})

    await _ml._broadcast_json(
        {
            "type": "finalize_progress",
            "step": 2,
            "total_steps": 5,
            "label": "Completing translations...",
            "eta_seconds": max(5, est_seconds - 5),
        }
    )

    _step_t0 = time.monotonic()
    _partial_finalize = False
    _pending_translation_count = 0
    if state.translation_queue:
        meeting_dir_for_quiesce = state.storage._meeting_dir(mid)
        # A4: race-safe quiesce - file is the authoritative store. From
        # the moment quiesce flips active, every late submit() persists
        # inline before returning. Recovery on next startup replays
        # idempotently via (meeting_id, segment_id, target_lang).
        result = await state.translation_queue.quiesce_meeting(
            mid,
            meeting_dir_for_quiesce,
            deadline_s=30.0,
        )
        if not result.drained_clean:
            _partial_finalize = True
            _pending_translation_count = result.item_count
            logger.warning(
                "finalize.translation_partial meeting=%s pending=%d backlog=%s",
                mid,
                result.item_count,
                result.backlog_path,
            )
        if result.deferred_post_quiesce:
            logger.info(
                "finalize.translation_late_submits meeting=%s persisted_to_backlog=%d",
                mid,
                result.deferred_post_quiesce,
            )
        state.translation_queue.bind_meeting(None)
        state.translation_queue.clear_meeting(mid)
    logger.info(
        "finalize.step=translation_drain meeting=%s took=%.1fs partial=%s",
        mid,
        time.monotonic() - _step_t0,
        _partial_finalize,
    )

    state.storage.flush_journal(mid)

    if state._eager_summary_task and not state._eager_summary_task.done():
        state._eager_summary_task.cancel()
        state._eager_summary_task = None

    if state.audio_writer:
        duration_ms = state.audio_writer.duration_ms
        state.audio_writer.close()
        state.audio_writer = None
        state.meeting_start_time = 0.0
        logger.info("Audio recording: %dms (%.1fs)", duration_ms, duration_ms / 1000)

    # ── Empty-meeting cleanup ─────────────────────────────────────
    import shutil as _empty_shutil

    _meeting_dir = state.storage._meeting_dir(mid)
    _journal_path = _meeting_dir / "journal.jsonl"
    _has_final = False
    if _journal_path.exists():
        try:
            _empty_journal_text = await asyncio.to_thread(_journal_path.read_text)
            for _line in _empty_journal_text.splitlines():
                if not _line.strip():
                    continue
                try:
                    _e = _json.loads(_line)
                except Exception:
                    continue
                if _e.get("is_final") and (_e.get("text") or "").strip():
                    _has_final = True
                    break
        except Exception:
            _has_final = True
    if not _has_final and preserve_empty:
        logger.info("Meeting %s stopped with zero events - preserving (preserve_empty=True)", mid)
    elif not _has_final:
        # SAFETY INVARIANT: never delete a meeting dir that still has real audio.
        _pcm = _meeting_dir / "audio" / "recording.pcm"
        _has_audio = _pcm.exists() and _pcm.stat().st_size > 0
        if _has_audio:
            logger.info(
                "Meeting %s stopped with zero journal events but has "
                "%d bytes of audio - preserving for reprocess",
                mid,
                _pcm.stat().st_size,
            )
        else:
            logger.info("Meeting %s stopped with zero events - deleting", mid)
            try:
                if _meeting_dir.exists():
                    _empty_shutil.rmtree(_meeting_dir)
            except Exception as e:
                logger.warning("Failed to delete empty meeting %s: %s", mid, e)
        await _ml._broadcast_json(
            {
                "type": "finalize_progress",
                "step": 6,
                "label": "Empty meeting discarded",
                "meeting_id": mid,
                "summary": {"discarded": True},
            }
        )
        await asyncio.sleep(0.3)
        for ws in list(state.ws_connections):
            with suppress(Exception):
                await ws.close(1000, "Meeting ended")
        state.ws_connections.clear()
        state._client_prefs.clear()
        for ws in list(state._audio_out_clients):
            with suppress(Exception):
                await ws.close(1000, "Meeting ended")
        state._audio_out_clients.clear()
        state._audio_out_prefs.clear()
        if state._speaker_pulse_task and not state._speaker_pulse_task.done():
            state._speaker_pulse_task.cancel()
            state._speaker_pulse_task = None
        if state._speaker_catchup_task and not state._speaker_catchup_task.done():
            state._speaker_catchup_task.cancel()
            state._speaker_catchup_task = None
        state._pending_speaker_events.clear()
        state._pending_speaker_timestamps.clear()
        state.current_meeting = None
        for task in list(state._background_tasks):
            if not task.done():
                task.cancel()
        state._background_tasks.clear()
        _clear_active_meeting()
        # Release recording's host-global GPU admission (A0); discard has no
        # finalize, so the GPU is free now.
        from meeting_scribe.runtime.gpu_admission import gpu_admission as _gpu_admission

        await _gpu_admission().release()
        return JSONResponse({"status": "discarded", "meeting_id": mid, "reason": "no_events"})

    # ── Phase A → Phase B boundary ───────────────────────────────
    #
    # Everything below up to the final return runs synchronously
    # under the lifecycle lock by default. With ``SCRIBE_BACKGROUND_FINALIZE=1``
    # we capture the local + state context, snapshot WS sets, clear
    # ``state.current_meeting`` so a new meeting can start, then spawn
    # the rest of the body as a background task and return 200 within
    # ~asr_flush + translation_drain (~25-30 s).
    #
    # The closure below reads ONLY from these locals (or singletons
    # storage/config). All mutating state.* writes are confined to
    # post-Phase-A cleanup so a new meeting's start is unaffected.
    if _ml._is_background_finalize_enabled():
        # Snapshot state that the closure must read. Anything cleared
        # here is for the next meeting's benefit.
        _ctx_detected_speakers = list(state.detected_speakers or [])
        _ctx_eager_summary_cache = state._eager_summary_cache
        _ctx_eager_summary_event_count = state._eager_summary_event_count
        # Clear in-state copies so the new meeting starts clean.
        state.detected_speakers = []
        state._eager_summary_cache = None
        state._eager_summary_event_count = 0
        # Clear the speaker-side state so the next meeting's Start
        # sees a clean slate. Speaker tasks were optional -
        # cancel-only-if-running.
        if state._speaker_pulse_task and not state._speaker_pulse_task.done():
            state._speaker_pulse_task.cancel()
            state._speaker_pulse_task = None
        if state._speaker_catchup_task and not state._speaker_catchup_task.done():
            state._speaker_catchup_task.cancel()
            state._speaker_catchup_task = None
        state._pending_speaker_events.clear()
        state._pending_speaker_timestamps.clear()
        # Snapshot WS sets so Phase B's `meeting_stopped` broadcast
        # reaches the OLD listeners; clear state.* so the new meeting
        # binds fresh sockets.
        _ctx_ws_connections = list(state.ws_connections)
        _ctx_audio_out_clients = list(state._audio_out_clients)
        state.ws_connections.clear()
        state._client_prefs.clear()
        state._audio_out_clients.clear()
        state._audio_out_prefs.clear()
        # Clear current_meeting + lifecycle-task tracker so a new
        # /api/meeting/start succeeds while Phase B keeps running.
        state.current_meeting = None
        for task in list(state._background_tasks):
            if not task.done():
                task.cancel()
        state._background_tasks.clear()
        _clear_active_meeting()
        # Release the recording lease so a new Start can acquire it
        # without blocking on Phase B's preempt round-trip. Phase B
        # acquires its own per-call lease via `_gpu_lease.run_phase_b_call`
        # for each GPU step, so dropping recording here is safe.
        from meeting_scribe.runtime.gpu_lease import gpu_lease as _gpu_lease

        try:
            await _gpu_lease().release_recording()
        except AssertionError:
            # Recording was never acquired (e.g. legacy path racing the
            # flag flip mid-meeting). Tolerate.
            pass
        # Release recording's host-global admission (A0). Phase B below
        # re-acquires its own admission session for its GPU steps, so a
        # new Start (or a prod re-record) is never blocked behind finalize.
        from meeting_scribe.runtime.gpu_admission import gpu_admission as _gpu_admission

        await _gpu_admission().release()

        # Eagerly transition to FINALIZING so the meetings list (and
        # any /api/meetings/{id} consumer) reflects "finalize is in
        # flight" immediately - without this, disk state stays at
        # RECORDING for the whole duration of Phase B and the UI shows
        # stale info. The Phase B body re-issues this transition
        # idempotently inside its `try`-block at the end (see
        # _finalize_phase_b_inline), but landing it here too means a
        # crash mid-Phase-B leaves a recoverable FINALIZING marker.
        try:
            state.storage.transition_state(mid, MeetingState.FINALIZING)
        except Exception as e:
            logger.warning(
                "Phase A: early FINALIZING transition failed mid=%s: %s",
                mid,
                e,
            )

        async def _phase_b_runner() -> None:
            from meeting_scribe.runtime.gpu_admission import (
                AdmissionRefused,
                gpu_admission,
            )

            try:
                # Coarse GPU admission for the whole Phase B work-session
                # (A0). Prod acquires immediately; a dev sidecar defers to a
                # live prod meeting (refused) and resumes finalize when idle.
                async with gpu_admission().session("finalize"):
                    await _ml._finalize_phase_b_inline(
                        mid=mid,
                        finalize_t0=_finalize_t0,
                        audio_duration_s=audio_duration_s,
                        est_seconds=est_seconds,
                        partial_finalize=_partial_finalize,
                        pending_translation_count=_pending_translation_count,
                        detected_speakers=_ctx_detected_speakers,
                        eager_summary_cache=_ctx_eager_summary_cache,
                        eager_summary_event_count=_ctx_eager_summary_event_count,
                        ws_connections=_ctx_ws_connections,
                        audio_out_clients=_ctx_audio_out_clients,
                    )
            except AdmissionRefused:
                logger.warning("phase_b deferred: GPU held by another instance mid=%s", mid)
                with suppress(Exception):
                    state.storage.transition_state(mid, MeetingState.INTERRUPTED)
                _ml._phase_b_tasks.pop(mid, None)
                return
            except Exception:
                logger.exception("phase_b runner failed mid=%s", mid)
                with suppress(Exception):
                    state.storage.transition_state(mid, MeetingState.INTERRUPTED)
                # Persist a failure-terminal sidecar so the inline
                # banner + corner toast see ground truth across reloads.
                # The last in-flight sidecar (if any) gives us the step
                # that was running when the exception fired - read it
                # back so the UI can say "Failed at step 5" instead of
                # an opaque "Failed".
                _last = None
                with suppress(Exception):
                    _last = state.storage.read_phase_b_progress(mid)
                _last_step = int((_last or {}).get("step") or 3)
                _last_label = str((_last or {}).get("label") or "Finalizing...")
                with suppress(Exception):
                    state.storage.write_phase_b_failure(
                        mid,
                        step=_last_step,
                        total=7,
                        label=_last_label,
                        code="phase_b_failed",
                        message=("Phase B finalize failed - try Reprocess to recover."),
                    )
                with suppress(Exception):
                    await _ml._broadcast_json(
                        {
                            "type": "background_finalize_progress",
                            "meeting_id": mid,
                            "step": _last_step,
                            "total_steps": 7,
                            "label": _last_label,
                            "terminal": True,
                            "error": True,
                            "code": "phase_b_failed",
                            "message": ("Phase B finalize failed - try Reprocess to recover."),
                        }
                    )
            finally:
                _ml._phase_b_tasks.pop(mid, None)

        bg = asyncio.create_task(_phase_b_runner(), name=f"finalize-phase-b-{mid}")
        _ml._phase_b_tasks[mid] = bg
        logger.info(
            "finalize.phase_a.complete meeting=%s took=%.1fs - Phase B running in background",
            mid,
            time.monotonic() - _finalize_t0,
        )
        return JSONResponse({"status": "finalizing", "meeting_id": mid, "phase_b": "running"})

    # ── Legacy path (SCRIBE_BACKGROUND_FINALIZE!=1): everything below
    # runs inline under the lifecycle lock, exactly as before.
    await _ml._broadcast_json(
        {
            "type": "finalize_progress",
            "step": 3,
            "total_steps": 6,
            "label": "Saving speaker data...",
            "eta_seconds": max(3, est_seconds - 10),
        }
    )
    if state.detected_speakers:
        state.storage.save_detected_speakers(mid, state.detected_speakers)
        logger.info("Saved %d detected speakers", len(state.detected_speakers))

    meeting_dir = state.storage._meeting_dir(mid)
    journal_path = meeting_dir / "journal.jsonl"
    pcm_path = meeting_dir / "audio" / "recording.pcm"

    await _ml._broadcast_json(
        {
            "type": "finalize_progress",
            "step": 4,
            "total_steps": 6,
            "label": "Running full-audio diarization...",
            "eta_seconds": max(5, int(audio_duration_s * 0.15)),
        }
    )

    # ── Decide whether the eager draft summary is usable ────────
    _n_final_events = 0
    if journal_path.exists():
        _draft_journal_text = await asyncio.to_thread(journal_path.read_text)
        for _line in _draft_journal_text.splitlines():
            if not _line.strip():
                continue
            try:
                _ev = _json.loads(_line)
            except Exception:
                continue
            if _ev.get("is_final") and (_ev.get("text") or "").strip():
                _n_final_events += 1

    _use_draft = (
        state._eager_summary_cache is not None
        and state._eager_summary_event_count > 0
        and _n_final_events > 0
        and (_n_final_events - state._eager_summary_event_count) / state._eager_summary_event_count
        <= 0.20
    )
    if _use_draft:
        logger.info(
            "Eager summary: draft usable (%d draft events, %d final events, %.0f%% growth)",
            state._eager_summary_event_count,
            _n_final_events,
            (_n_final_events - state._eager_summary_event_count)
            / state._eager_summary_event_count
            * 100,
        )
    elif state._eager_summary_cache is not None:
        logger.info(
            "Eager summary: draft stale (%d draft events → %d final events), will regenerate",
            state._eager_summary_event_count,
            _n_final_events,
        )

    # ── Start summary LLM call in parallel with diarization ───
    _parallel_summary_task: asyncio.Task | None = None
    _summary_attempt_id: int = 0
    _summary_dir = state.storage._meeting_dir(mid)
    _partial_extra: dict[str, Any] = (
        {"partial": True, "pending_translation_count": _pending_translation_count}
        if _partial_finalize
        else {}
    )
    if not _use_draft:
        from meeting_scribe.summary import generate_summary as _gen_summary

        _summary_attempt_id = next_attempt_id(_summary_dir)
        write_status(
            _summary_dir,
            SummaryStatus.GENERATING,
            attempt_id=_summary_attempt_id,
            journal_path=journal_path,
            extra=_partial_extra,
        )

        async def _parallel_summary():
            return await _gen_summary(
                _summary_dir,
                vllm_url=state.config.translate_vllm_url,
            )

        _parallel_summary_task = asyncio.create_task(_parallel_summary())

    if journal_path.exists() and pcm_path.exists():
        try:
            from meeting_scribe.pipeline.diarize import _diarize_full_audio
            from meeting_scribe.pipeline.quality import _audio_quality_report
            from meeting_scribe.pipeline.speaker_attach import (
                _attach_speakers_to_events,
            )

            events_by_sid: dict[str, dict] = {}
            _attach_journal_text = await asyncio.to_thread(journal_path.read_text)
            for line in _attach_journal_text.splitlines():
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
                # Default `shadow` so every finalize emits a structured
                # comparison line we can grep before promoting to `on`.
                # Behavior is unchanged - finalize artifacts still come
                # from the full-pass - only the comparison logging is
                # added. Set `SCRIBE_FINALIZE_DIARIZE_FAST=off` to
                # silence the comparison entirely; `=on` to skip the
                # full-pass once shadow data justifies it (see plan
                # A5: < 1% segment_disagree_rate on ≥ 5 meetings).
                _fast_mode = os.environ.get("SCRIBE_FINALIZE_DIARIZE_FAST", "shadow").lower()
                if _fast_mode not in ("off", "shadow", "on"):
                    _fast_mode = "off"

                logger.info(
                    "Stop: diarize_fast_mode=%s, %d events (%.0fMB audio)",
                    _fast_mode,
                    len(events_by_sid),
                    pcm_path.stat().st_size / 1024 / 1024,
                )

                # Always build the fast-path consolidation if we'll use
                # it OR if shadow mode is on. Cheap (no model call).
                from meeting_scribe.pipeline.diarize_consolidate import (
                    compare_diarize_results,
                    consolidate_from_events,
                )

                fast_segments: list = []
                if _fast_mode in ("shadow", "on"):
                    fast_segments = consolidate_from_events(events_by_sid)

                # Track standard + exclusive segments separately. Fast
                # mode (event-based consolidation) only produces standard
                # segments, so exclusive stays empty there and
                # _attach_speakers_to_events falls back to standard-only
                # behaviour gracefully.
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
                    diarize_result = await _diarize_full_audio(
                        pcm_data,
                        (resolve_diarize_url() or state.config.diarize_url),
                        max_speakers=8,
                        min_speakers=2,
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
                    # See plans/2026-Q3-followups.md C2.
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

    await _ml._broadcast_json(
        {
            "type": "finalize_progress",
            "step": 5,
            "total_steps": 6,
            "label": "Generating timeline...",
            "eta_seconds": 5,
        }
    )
    _timeline_t0 = time.monotonic()
    _generate_timeline(mid)
    logger.info(
        "finalize.step=timeline meeting=%s took=%.1fs",
        mid,
        time.monotonic() - _timeline_t0,
    )

    await _ml._broadcast_json(
        {
            "type": "finalize_progress",
            "step": 6,
            "total_steps": 6,
            "label": "Generating meeting summary...",
            "eta_seconds": 3,
        }
    )
    _summary_t0 = time.monotonic()
    summary: dict[str, Any] = {}
    if _use_draft:
        summary = state._eager_summary_cache or {}
        try:
            from meeting_scribe.summary import (
                _calculate_speaker_stats,
                build_transcript_text,
            )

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
            logger.info(
                "Eager summary: promoted draft to final (%d events)",
                len(events),
            )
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
            _summary_attempt_id = next_attempt_id(_summary_dir)
            write_status(
                _summary_dir,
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

                meeting_dir = state.storage._meeting_dir(mid)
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
            # ``_parallel_summary_task`` captured ``events`` at task start -
            # before ``_generate_speaker_data`` rewrote cluster_ids to
            # seq_index. The narrative content is fine (the LLM works from
            # transcript text), but ``speaker_stats`` ends up referencing
            # pre-rewrite raw cluster IDs, often inverted relative to
            # ``detected_speakers.json``. Recompute against the rewritten
            # journal so the on-disk summary's stats line up with the
            # speaker list the rest of the UI joins on. Matches the
            # draft-promote branch above.
            if isinstance(summary, dict) and "error_code" not in summary:
                with suppress(Exception):
                    from meeting_scribe.summary import (
                        _calculate_speaker_stats,
                        build_transcript_text,
                    )

                    _meeting_dir = state.storage._meeting_dir(mid)
                    _events, _ = build_transcript_text(_meeting_dir)
                    _speakers_path = _meeting_dir / "detected_speakers.json"
                    _speakers: list[dict] = []
                    if _speakers_path.exists():
                        with suppress(Exception):
                            _speakers = _json.loads(_speakers_path.read_text())
                    summary["speaker_stats"] = _calculate_speaker_stats(_events, _speakers)
                    if isinstance(summary.get("metadata"), dict):
                        summary["metadata"].update(
                            {
                                "num_segments": len(_events),
                                "num_speakers": len(summary["speaker_stats"]),
                            }
                        )
                    (_meeting_dir / "summary.json").write_text(
                        _json.dumps(summary, indent=2, ensure_ascii=False) + "\n"
                    )
            write_status(
                _summary_dir,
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
                _summary_dir,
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

    state._eager_summary_cache = None
    state._eager_summary_event_count = 0

    try:
        state.storage.transition_state(mid, MeetingState.FINALIZING)
        state.storage.transition_state(mid, MeetingState.COMPLETE)
    except Exception as e:
        logger.warning("Stop transition error: %s", e)
    logger.info(
        "finalize.total meeting=%s took=%.1fs",
        mid,
        time.monotonic() - _finalize_t0,
    )

    # In-session backlog drain: when finalize completed with pending
    # translations persisted to ``pending_translations.jsonl``, the
    # translation backend is now free (no live meeting holding the
    # queue). Kick the same recovery path the lifespan-startup hook
    # uses so the operator doesn't have to restart the server to see
    # the late translations land + summary.status flip from partial→
    # complete. The replay helper short-circuits if a new live meeting
    # has already grabbed the queue, so this is safe to fire-and-forget.
    if _partial_finalize and _pending_translation_count > 0:

        async def _drain_backlog() -> None:
            try:
                from meeting_scribe.runtime.translation_recovery import (
                    _replay_one_meeting,
                )

                meeting_dir = state.storage._meeting_dir(mid)
                await _replay_one_meeting(meeting_dir)
            except Exception:
                logger.exception("post-finalize backlog drain failed meeting=%s", mid)

        _drain_task = asyncio.create_task(_drain_backlog(), name=f"backlog-drain-{mid}")
        state._background_tasks.add(_drain_task)
        _drain_task.add_done_callback(state._background_tasks.discard)

    await _ml._broadcast_json(
        {
            "type": "finalize_progress",
            "step": 6,
            "label": "Done!",
            "meeting_id": mid,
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

    await asyncio.sleep(0.5)
    for ws in list(state.ws_connections):
        with suppress(Exception):
            await ws.close(1000, "Meeting ended")
    state.ws_connections.clear()
    state._client_prefs.clear()
    for ws in list(state._audio_out_clients):
        with suppress(Exception):
            await ws.close(1000, "Meeting ended")
    state._audio_out_clients.clear()
    state._audio_out_prefs.clear()

    if state._speaker_pulse_task and not state._speaker_pulse_task.done():
        state._speaker_pulse_task.cancel()
        state._speaker_pulse_task = None
    if state._speaker_catchup_task and not state._speaker_catchup_task.done():
        state._speaker_catchup_task.cancel()
        state._speaker_catchup_task = None
    state._pending_speaker_events.clear()
    state._pending_speaker_timestamps.clear()

    state.current_meeting = None
    for task in list(state._background_tasks):
        if not task.done():
            task.cancel()
    state._background_tasks.clear()

    _clear_active_meeting()
    # Legacy inline finalize ran its GPU work (diarize + summary) under the
    # host-global admission acquired at record start; release it now (A0).
    from meeting_scribe.runtime.gpu_admission import gpu_admission as _gpu_admission

    await _gpu_admission().release()
    logger.info("Meeting stopped: %s", mid)

    return JSONResponse({"status": "complete", "meeting_id": mid})
