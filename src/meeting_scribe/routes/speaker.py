"""Per-meeting speaker editing routes.

The four endpoints in this module all mutate the speaker side of a
recorded meeting - segment-level renames, cluster-level renames,
speaker→seat binds, and the read endpoint that the review UI polls
for the current state.

All four are atomic across multiple files (journal.jsonl,
detected_speakers.json, room.json, sometimes summary.json) and
broadcast to live WS clients when the meeting is still active so
the rename appears immediately on every open tab.
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import re
from contextlib import suppress
from pathlib import Path

import fastapi
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from meeting_scribe.runtime import state
from meeting_scribe.server_support.broadcast import _broadcast_json
from meeting_scribe.server_support.safe_paths import _safe_meeting_dir
from meeting_scribe.server_support.summary_normalize import (
    apply_speaker_corrections,
    build_name_map,
)

logger = logging.getLogger(__name__)

router = APIRouter()


# ── Speaker-name validation ───────────────────────────────────────────

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_SPEAKER_PLACEHOLDER_RE = re.compile(r"^\s*Speaker\s+(\d+)\s*$")
_MAX_NAME_LEN = 64


def _validate_speaker_name(name: str, target_cluster_id: int | None = None) -> str | None:
    """Return an error message if ``name`` is invalid, else ``None``.

    Mirrors the client-side rules in
    ``static/js/scribe/lib/speaker-name-validate.js``. Last line of
    defense for direct API clients / future callers; the UI validates
    before any optimistic mutation.
    """
    if not name:
        return "Name required"
    if len(name) > _MAX_NAME_LEN:
        return f"Name too long (max {_MAX_NAME_LEN} chars)"
    if _CONTROL_CHARS_RE.search(name):
        return "Name contains control characters"
    if "<" in name or ">" in name:
        return "Name may not contain < or >"
    # Reject collisions with the placeholder pattern for OTHER clusters
    # (would collide with the normalizer's word-boundary regex). Same-
    # cluster placeholder is a harmless no-op rename → fine.
    m = _SPEAKER_PLACEHOLDER_RE.match(name)
    if m:
        try:
            requested_cid = int(m.group(1))
        except ValueError:
            return None
        if target_cluster_id is not None and requested_cid != target_cluster_id:
            return f'Name "{name}" collides with another cluster placeholder'
    return None


# ── Summary regen coalescing ──────────────────────────────────────────

# Per-meeting locks + pending-task registry. Concurrent cluster renames
# on the same meeting collapse into one debounced regen pair (instant
# substitution pass + slow LLM pass).
_REGEN_DEBOUNCE_S = 1.5
_propagate_locks: dict[str, asyncio.Lock] = {}
_propagate_pending: dict[str, asyncio.Task] = {}


def _meeting_lock(meeting_id: str) -> asyncio.Lock:
    lock = _propagate_locks.get(meeting_id)
    if lock is None:
        lock = asyncio.Lock()
        _propagate_locks[meeting_id] = lock
    return lock


def _invalidate_summary_caches(meeting_dir: Path) -> int:
    """Delete every ``summary_{lang}.json`` translated cache. Lazy
    re-translation runs on the next ``GET /summary?lang=...`` call.
    Returns the count of files removed (informational)."""
    removed = 0
    for cache_path in meeting_dir.glob("summary_*.json"):
        try:
            cache_path.unlink()
            removed += 1
        except OSError as exc:
            logger.warning("Failed to delete translated cache %s: %s", cache_path, exc)
    return removed


async def _propagate_rename(meeting_id: str, meeting_dir: Path) -> None:
    """Coalesced post-rename propagation.

    Steps (run inside the per-meeting lock with a short debounce):

    1. Recompute ``speaker_lanes.json`` + ``timeline.json`` from the
       corrected journal so every downstream API sees the rename.
    2. Invalidate translated-summary caches.
    3. **Instant pass**: load summary.json, apply word-boundary speaker
       corrections against the current ``detected_speakers.json``,
       persist back. Broadcast ``summary_regenerated`` so any open UI
       re-fetches immediately.
    4. **Background pass**: re-run the LLM on the corrected journal so
       prose flows naturally around the new names. Persist + broadcast
       ``summary_regenerated`` again on completion. Best-effort: the
       instant pass already gave the operator a usable summary.

    Concurrent calls for the same ``meeting_id`` collapse into one
    debounced run - typically 1-3 cluster renames fired in parallel
    from ``showSpeakerModal`` map to a single propagation.
    """
    from meeting_scribe.server_support.meeting_artifacts import (
        _generate_speaker_data,
        _generate_timeline,
    )

    pending = _propagate_pending.get(meeting_id)
    if pending and not pending.done():
        # An earlier rename is still inside the debounce window; its
        # run will see our changes.
        return

    async def _run() -> None:
        try:
            await asyncio.sleep(_REGEN_DEBOUNCE_S)
            async with _meeting_lock(meeting_id):
                # 1. Regenerate speaker_lanes.json + timeline.json
                try:
                    journal_path = meeting_dir / "journal.jsonl"
                    if journal_path.exists():
                        _generate_speaker_data(meeting_dir, journal_path, _json)
                    _generate_timeline(meeting_id)
                except Exception as exc:
                    logger.warning("propagate: speaker/timeline regen failed: %s", exc)

                # 2. Invalidate translated-summary caches
                removed = _invalidate_summary_caches(meeting_dir)
                if removed:
                    logger.info("propagate: cleared %d translated cache file(s)", removed)

                # 3. Instant substitution pass over summary.json
                summary_path = meeting_dir / "summary.json"
                if summary_path.exists():
                    try:
                        summary = _json.loads(summary_path.read_text())
                        normalized = apply_speaker_corrections(summary, build_name_map(meeting_dir))
                        summary_path.write_text(
                            _json.dumps(normalized, indent=2, ensure_ascii=False)
                        )
                        await _broadcast_json(
                            {"type": "summary_regenerated", "meeting_id": meeting_id}
                        )
                    except Exception as exc:
                        logger.warning("propagate: instant pass failed: %s", exc)

            # 4. Background LLM regen (outside the lock - long-running)
            await _regen_summary_llm(meeting_id, meeting_dir)
        finally:
            _propagate_pending.pop(meeting_id, None)

    _propagate_pending[meeting_id] = asyncio.create_task(_run())


async def _regen_summary_llm(meeting_id: str, meeting_dir: Path) -> None:
    """Run the slow LLM summary regen on the corrected journal,
    persist, invalidate caches, broadcast. Best-effort."""
    summary_path = meeting_dir / "summary.json"
    if not summary_path.exists():
        return
    try:
        from meeting_scribe.summary import generate_summary

        summary = await generate_summary(meeting_dir, vllm_url=state.config.translate_vllm_url)
        if summary and not summary.get("error"):
            summary_path.write_text(_json.dumps(summary, indent=2, ensure_ascii=False))
            # LLM rewrote prose - translated caches are now doubly
            # stale (different sentences entirely).
            _invalidate_summary_caches(meeting_dir)
            await _broadcast_json({"type": "summary_regenerated", "meeting_id": meeting_id})
    except Exception as exc:
        logger.warning("propagate: LLM regen failed: %s", exc)


@router.put("/api/meetings/{meeting_id}/events/{segment_id}/speaker")
async def update_segment_speaker(
    meeting_id: str, segment_id: str, request: fastapi.Request
) -> JSONResponse:
    """Rename a speaker. Updates journal, state.detected_speakers.json, and room.json."""
    body = await request.json()
    speaker_name = (body.get("speaker_name") or body.get("display_name") or "").strip()
    old_name = (body.get("old_name") or "").strip()
    err = _validate_speaker_name(speaker_name)
    if err:
        return JSONResponse({"error": err}, status_code=422)

    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir:
        return JSONResponse({"error": "Invalid meeting ID"}, status_code=400)
    journal_path = meeting_dir / "journal.jsonl"
    if not journal_path.exists():
        return JSONResponse({"error": "Meeting not found"}, status_code=404)

    # 1. Append correction to journal
    correction = {
        "type": "speaker_correction",
        "segment_id": segment_id,
        "speaker_name": speaker_name,
    }
    with journal_path.open("a") as f:
        f.write(_json.dumps(correction) + "\n")

    # 2. Update state.detected_speakers.json (if old_name provided)
    if old_name:
        speakers_path = meeting_dir / "detected_speakers.json"
        if speakers_path.exists():
            with suppress(Exception):
                speakers = _json.loads(speakers_path.read_text())
                changed = False
                for s in speakers:
                    if s.get("display_name") == old_name:
                        s["display_name"] = speaker_name
                        changed = True
                if changed:
                    speakers_path.write_text(_json.dumps(speakers, indent=2))

        # 3. Update room.json seat names
        room_path = meeting_dir / "room.json"
        if room_path.exists():
            with suppress(Exception):
                room = _json.loads(room_path.read_text())
                changed = False
                for seat in room.get("seats", []):
                    if seat.get("speaker_name") == old_name:
                        seat["speaker_name"] = speaker_name
                        changed = True
                if changed:
                    room_path.write_text(_json.dumps(room, indent=2))

        # speaker_lanes.json uses cluster_id keys - names come from state.detected_speakers (already updated above)

    return JSONResponse(
        {"status": "updated", "segment_id": segment_id, "speaker_name": speaker_name}
    )


_SAMPLE_SEGMENT_MAX_MS = 8000


def _pick_sample_segment(blocks: list[dict]) -> dict | None:
    """Return the longest contiguous lane block for a cluster, capped
    at ``_SAMPLE_SEGMENT_MAX_MS`` so the rename-modal preview clip
    stays under ~8 s. The cap trims from the END, preserving the
    block's natural onset (better for voice recognition).
    """
    best: dict | None = None
    best_dur = -1
    for b in blocks or []:
        try:
            dur = int(b.get("end_ms", 0)) - int(b.get("start_ms", 0))
        except TypeError, ValueError:
            continue
        if dur > best_dur:
            best = b
            best_dur = dur
    if best is None:
        return None
    start_ms = int(best.get("start_ms", 0))
    end_ms = int(best.get("end_ms", 0))
    if end_ms - start_ms > _SAMPLE_SEGMENT_MAX_MS:
        end_ms = start_ms + _SAMPLE_SEGMENT_MAX_MS
    return {
        "segment_id": best.get("segment_id"),
        "start_ms": start_ms,
        "end_ms": end_ms,
    }


@router.get("/api/meetings/{meeting_id}/speakers")
async def get_meeting_speakers(meeting_id: str) -> JSONResponse:
    """Get detected speakers for a meeting.

    Each speaker entry is augmented with a ``sample_segment`` field
    when ``speaker_lanes.json`` is available: the longest contiguous
    block for that cluster, capped at 8 s. The rename modal uses this
    to play a representative sample so the operator can verify the
    voice before assigning a name. ``sample_segment`` is ``None`` when
    no lane data exists or the cluster has no blocks.
    """
    speakers = state.storage.load_detected_speakers(meeting_id)

    meeting_dir = _safe_meeting_dir(meeting_id)
    lanes: dict[str, list[dict]] = {}
    if meeting_dir is not None:
        lanes_path = meeting_dir / "speaker_lanes.json"
        if lanes_path.exists():
            with suppress(_json.JSONDecodeError, OSError):
                lanes = _json.loads(lanes_path.read_text())

    enriched: list[dict] = []
    for sp in speakers:
        entry = dict(sp)
        cid = entry.get("cluster_id", entry.get("speaker_id"))
        try:
            cid_str = str(int(cid)) if cid is not None else None
        except TypeError, ValueError:
            cid_str = None
        entry["sample_segment"] = _pick_sample_segment(lanes.get(cid_str, [])) if cid_str else None
        enriched.append(entry)

    return JSONResponse({"speakers": enriched})


@router.put("/api/meetings/{meeting_id}/clusters/{cluster_id}/name")
async def rename_cluster(
    meeting_id: str, cluster_id: str, request: fastapi.Request
) -> JSONResponse:
    """Cluster-level rename - the canonical "rename a speaker" path.

    Full atomic rewrite across every artifact that bakes the speaker
    label by value:

    1. Capture the OLD display_name from detected_speakers.json
       (server-side - no client trust) so room.json's name-keyed seat
       rewrite stays in sync without the caller having to pass it.
    2. Rewrite ``journal.jsonl`` event identities (so the summary-regen
       LLM sees the new name; ``_load_and_dedup_events`` ignores
       ``speaker_correction`` rows).
    3. Update ``detected_speakers.json[cluster_id].display_name``.
    4. Sweep ``room.json`` seats, rename any seat whose
       ``speaker_name`` matched the old display name.
    5. Broadcast ``speaker_rename`` to live WS clients.
    6. Schedule ``_propagate_rename`` (debounced + coalesced) to
       refresh speaker_lanes/timeline, invalidate translated caches,
       run instant + LLM summary regen.

    Strict superset of the legacy ``speaker_correction``-append flow
    and a strict superset of the room/journal slice of
    ``POST /speakers/assign``.
    """
    body = await request.json()
    new_name = (body.get("speaker_name") or body.get("display_name") or "").strip()

    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir:
        return JSONResponse({"error": "Invalid meeting ID"}, status_code=400)
    journal_path = meeting_dir / "journal.jsonl"
    if not journal_path.exists():
        return JSONResponse({"error": "Meeting not found"}, status_code=404)

    try:
        target_cid = int(cluster_id)
    except TypeError, ValueError:
        return JSONResponse({"error": "Invalid cluster_id"}, status_code=400)

    # Validate name AFTER we have target_cid (placeholder-collision
    # check needs the target).
    err = _validate_speaker_name(new_name, target_cluster_id=target_cid)
    if err:
        return JSONResponse({"error": err}, status_code=422)

    # 1. Capture old display_name from detected_speakers.json so we
    # can rewrite room.json seats by name. Falls back to the
    # placeholder ``Speaker {cid}`` if the entry doesn't exist yet.
    speakers_path = meeting_dir / "detected_speakers.json"
    old_display_name = f"Speaker {target_cid}"
    speakers_list: list[dict] = []
    if speakers_path.exists():
        with suppress(Exception):
            speakers_list = _json.loads(speakers_path.read_text())
            for s in speakers_list:
                sp_cid = s.get("cluster_id")
                if sp_cid is not None and int(sp_cid) == target_cid:
                    captured = (s.get("display_name") or "").strip()
                    if captured:
                        old_display_name = captured
                    break

    # 2. Rewrite journal identities (so the LLM regen sees the new
    # name; downstream consumers like
    # ``summary.py:_load_and_dedup_events`` read identity directly).
    updated_events = state.storage.update_journal_speaker_identity(meeting_id, target_cid, new_name)

    # 3. Persist detected_speakers.json with the new display_name
    if speakers_path.exists():
        with suppress(Exception):
            # Re-read in case the file changed between step 1 and now.
            speakers_list = _json.loads(speakers_path.read_text())
            for s in speakers_list:
                sp_cid = s.get("cluster_id")
                if sp_cid is not None and int(sp_cid) == target_cid:
                    s["display_name"] = new_name
            speakers_path.write_text(_json.dumps(speakers_list, indent=2))

    # 4. Sweep room.json seats by old name. The seat list is small;
    # a linear scan is fine.
    room_path = meeting_dir / "room.json"
    if room_path.exists():
        with suppress(Exception):
            room = _json.loads(room_path.read_text())
            changed = False
            for seat in room.get("seats", []):
                if seat.get("speaker_name") == old_display_name:
                    seat["speaker_name"] = new_name
                    changed = True
            if changed:
                room_path.write_text(_json.dumps(room, indent=2))

    # 5. Broadcast to live WS clients
    with suppress(Exception):
        await _broadcast_json(
            {
                "type": "speaker_rename",
                "cluster_id": target_cid,
                "display_name": new_name,
                "affected_segments": updated_events,
            }
        )

    # 6. Schedule debounced propagation (lanes/timeline/cache/summary)
    asyncio.create_task(_propagate_rename(meeting_id, meeting_dir))

    logger.info(
        "Cluster rename: cluster=%d '%s' → '%s' (events=%d)",
        target_cid,
        old_display_name,
        new_name,
        updated_events,
    )

    return JSONResponse(
        {
            "status": "renamed",
            "cluster_id": target_cid,
            "old_display_name": old_display_name,
            "display_name": new_name,
            "affected_segments": updated_events,
        }
    )


@router.post("/api/meetings/{meeting_id}/speakers/assign")
async def assign_speaker_to_seat(
    meeting_id: str,
    request: fastapi.Request,
) -> JSONResponse:
    """Bind a detected voice cluster to a seat and/or name.

    Body: {cluster_id: int, seat_id: str | null, display_name: str}

    Atomic multi-file update:
    - Updates room.json (sets speaker_name on matching seat)
    - Updates state.detected_speakers.json (sets display_name for cluster_id)
    - Rewrites journal.jsonl (sets speakers[0].identity for matching events)
    - Regenerates speaker_lanes.json via _generate_speaker_data

    Returns the updated state.detected_speakers list.
    """
    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir:
        return JSONResponse({"error": "Invalid meeting ID"}, status_code=400)

    try:
        body = await request.json()
        cluster_id = int(body.get("cluster_id"))
        seat_id = body.get("seat_id")  # may be None to unbind
        display_name = str(body.get("display_name", "")).strip()
    except Exception as e:
        return JSONResponse({"error": f"Invalid request: {e}"}, status_code=422)

    err = _validate_speaker_name(display_name, target_cluster_id=cluster_id)
    if err:
        return JSONResponse({"error": err}, status_code=422)

    # 1. Update room.json - find seat_id, set speaker_name
    layout = state.storage.load_room_layout(meeting_id)
    if layout and seat_id:
        for seat in layout.seats:
            if seat.seat_id == seat_id:
                seat.speaker_name = display_name
            elif seat.speaker_name == display_name:
                # Unbind any other seat that had this name
                seat.speaker_name = ""
        state.storage.save_room_layout(meeting_id, layout)

    # 2. Update state.detected_speakers.json
    speakers_path = meeting_dir / "detected_speakers.json"
    if speakers_path.exists():
        try:
            speakers_list = _json.loads(speakers_path.read_text())
            for sp in speakers_list:
                sp_cluster = sp.get("cluster_id", sp.get("speaker_id"))
                try:
                    sp_cluster_int = int(sp_cluster) if sp_cluster is not None else -1
                except ValueError, TypeError:
                    sp_cluster_int = -1
                if sp_cluster_int == cluster_id:
                    sp["display_name"] = display_name
            speakers_path.write_text(_json.dumps(speakers_list, indent=2))
        except (_json.JSONDecodeError, OSError) as e:
            logger.warning("Failed to update state.detected_speakers.json: %s", e)

    # 3. Rewrite journal.jsonl - set speakers[0].identity for matching events
    updated_events = state.storage.update_journal_speaker_identity(
        meeting_id,
        cluster_id,
        display_name,
    )

    # 4. Schedule shared propagation: regenerate speaker_lanes.json +
    # timeline.json, invalidate translated-summary caches, run the
    # instant summary substitution pass, then the slow LLM regen.
    # Debounced + coalesced - see _propagate_rename docstring.
    asyncio.create_task(_propagate_rename(meeting_id, meeting_dir))

    # 5. Broadcast if this is the active meeting
    if state.current_meeting and state.current_meeting.meeting_id == meeting_id:
        await _broadcast_json(
            {
                "type": "speaker_assignment",
                "cluster_id": cluster_id,
                "seat_id": seat_id,
                "display_name": display_name,
            }
        )

    updated_speakers = state.storage.load_detected_speakers(meeting_id)
    return JSONResponse(
        {
            "status": "ok",
            "cluster_id": cluster_id,
            "display_name": display_name,
            "seat_id": seat_id,
            "updated_events": updated_events,
            "speakers": updated_speakers,
        }
    )
