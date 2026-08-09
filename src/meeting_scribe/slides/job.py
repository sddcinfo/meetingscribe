"""Async job runner for the slide translation pipeline.

Orchestrates the full flow:
  1. Upload -> sandboxed extract (validate + render originals + extract text)
  2. Activate deck (original PNGs ready -> viewers can see slides)
  3. Translate text via TranslationQueue (slide items, optional-only priority)
  4. Sandboxed reinsert (reinsert translations + render translated slides)

Supports cancel-and-replace: a new upload cancels any in-progress job.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import threading
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class MeetingSlideState:
    """Per-meeting slide cursor, deck identity, metadata, and version.

    Held one-per-meeting in ``SlideJobRunner._meeting_states``. Bundling the
    deck id, cursor, deck metadata, and a monotonic version into a single
    meeting-keyed unit (rather than process-global singletons) is what keeps a
    past-meeting deck review from moving, re-bounding, or re-versioning the
    LIVE meeting's slide state: every mutation targets exactly one meeting.
    """

    deck_id: str | None = None
    current_slide_index: int = 0
    meta: dict | None = None
    slide_state_version: int = 0

    @property
    def total_slides(self) -> int:
        return self.meta.get("total_slides", 0) if self.meta else 0


# Stats helpers + the heavy translation pipeline live in sibling modules
# (size ceiling). Re-exported so meeting_scribe.slides.job stays the import path.
from meeting_scribe.slides.job_pipeline import _PipelineMixin
from meeting_scribe.slides.job_stats import (  # noqa: F401
    _DEFAULT_STATS_DIR,
    _STATS_FILENAME,
    EXPRESS_BATCH_SCHEDULE,
    EXPRESS_BATCH_STEADY,
    _DeckStats,
    _emit_deck_stats,
    _resolve_stats_path,
    express_batch_threshold,
)


class SlideJobRunner(_PipelineMixin):
    """Manages the lifecycle of slide processing jobs for a meeting."""

    def __init__(
        self,
        meetings_dir: Path,
        translate_fn: Callable[..., Awaitable[str | None]],
        broadcast_fn: Callable[[dict], Awaitable[None]],
    ) -> None:
        """
        Args:
            meetings_dir: Base meetings directory (contains {meeting_id}/).
            translate_fn: Async function to translate text. Signature:
                translate_fn(text: str, source_lang: str, target_lang: str,
                             system_prompt: str, max_tokens: int) -> str | None
            broadcast_fn: Async function to broadcast WS events to viewers.
        """
        self._meetings_dir = meetings_dir
        self._translate_fn = translate_fn
        self._broadcast_fn = broadcast_fn

        self._current_task: asyncio.Task | None = None
        self._cancelled = False

        # Fire-and-forget tasks the pipeline spawns that can still WRITE into
        # the meeting's slide tree after the main job returns (e.g. the
        # post-express translated-PDF finalizer). Tracked so cancel/delete can
        # quiesce them before the meeting dir is removed; without this a late
        # finalizer recreates files into a just-deleted tree.
        self._detached_tasks: set[asyncio.Task] = set()

        # Per-meeting slide state, keyed by meeting_id. Deck id + cursor +
        # deck metadata + a monotonic version travel together (see
        # MeetingSlideState) so a past-meeting deck review can never corrupt
        # the LIVE meeting's cursor/bounds. The lock makes every deck
        # activation / cursor move atomic with its version bump, so the
        # version strictly orders every change for a given meeting.
        self._state_lock = threading.Lock()
        self._meeting_states: dict[str, MeetingSlideState] = {}

        # Deck id of the single in-flight pipeline job (at most one runs at a
        # time behind _current_task). Used only for in_flight() reporting and
        # the per-deck translation-stats lookup, NOT for viewer cursor state,
        # which is meeting-keyed in _meeting_states above.
        self._running_deck_id: str | None = None

        # Per-deck translation stats. Keyed by deck_id while a job is
        # in-flight; emitted to the JSONL sink on job completion (or on
        # cancel/failure, so aborted jobs still produce a diagnostic row).
        # See ``_emit_deck_stats()``.
        self._deck_stats: dict[str, _DeckStats] = {}

    def is_running(self) -> bool:
        """Return True iff a slide-processing task is currently in flight.

        Used by ``meeting-scribe drain`` to block the model-unload step
        until the current deck has either finished reinsertion, failed,
        or been cancelled.
        """
        return self._current_task is not None and not self._current_task.done()

    async def cancel_current_job(self) -> bool:
        """Force-cancel the currently-running slide pipeline, if any.

        Returns True iff a job was actually cancelled.  Used by
        ``meeting-scribe drain --force`` when the operator chooses to
        drop in-flight work (e.g., mid-reinsert of a 50-slide deck)
        rather than wait for it to finish.  The partially-produced deck
        stays on disk marked as failed; the user can re-upload later.
        """
        if not (self._current_task and not self._current_task.done()):
            return False
        self._cancelled = True
        self._current_task.cancel()
        try:
            await self._current_task
        except asyncio.CancelledError, Exception:
            pass
        logger.warning("Force-cancelled in-flight slide pipeline (drain --force)")
        return True

    def _track_detached(self, task: asyncio.Task) -> None:
        """Register a fire-and-forget pipeline task so cancel/delete can drain
        it before removing the meeting dir. The done-callback keeps the set
        from growing without bound."""
        self._detached_tasks.add(task)
        task.add_done_callback(self._detached_tasks.discard)

    async def cancel_meeting_tasks(self, meeting_id: str) -> None:
        """Cancel and await every writer that can still touch this meeting's
        slide tree: the main pipeline job AND the detached finalizer tasks.

        Called on the cancel/delete path BEFORE the meeting dir is removed, so
        no slide write lands after ``rmtree``. ``meeting_id`` is accepted for a
        symmetric call site; the runner only ever holds one active meeting's
        work. Bounded so a stuck task cannot wedge cancel.
        """
        _ = meeting_id
        await self.cancel_current_job()
        tasks = [t for t in self._detached_tasks if not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5.0)
            except TimeoutError:
                logger.warning("cancel_meeting_tasks: detached slide tasks did not drain in time")

    def in_flight(self) -> dict[str, int | bool | str]:
        """Return a coarse snapshot of in-flight slide work.

        Lightweight enough to call in a polling loop (no locks, no I/O).
        Includes the current deck_id if a job is running, and the per-deck
        translation counters from live stats so drain can show meaningful
        progress.
        """
        if not self.is_running():
            return {"running": False}

        deck_id = self._running_deck_id or ""
        stats = self._deck_stats.get(deck_id)
        return {
            "running": True,
            "deck_id": deck_id,
            "runs_requested": stats.runs_requested if stats else 0,
            "runs_returned": stats.runs_returned if stats else 0,
            "parse_failures": stats.parse_failures if stats else 0,
        }

    def total_slides_for(self, meeting_id: str) -> int:
        """Total slide count of a meeting's active deck (0 if none in memory)."""
        with self._state_lock:
            st = self._meeting_states.get(meeting_id)
            return st.total_slides if st is not None else 0

    def _activate_state(self, meeting_id: str, deck_id: str, meta: dict | None) -> int:
        """Point ``meeting_id`` at ``deck_id``, reset its cursor to 0, bump its
        version. Returns the new ``slide_state_version``.

        The lock spans the whole read-modify-write so the version increment is
        atomic with the deck + cursor change: a deck activation is one strictly
        orderable step, never observed half-applied.
        """
        with self._state_lock:
            st = self._meeting_states.setdefault(meeting_id, MeetingSlideState())
            st.deck_id = deck_id
            st.current_slide_index = 0
            st.meta = meta
            st.slide_state_version += 1
            return st.slide_state_version

    def _update_state_meta(self, meeting_id: str, meta: dict | None) -> None:
        """Refresh a meeting's cached deck metadata (e.g. a fuller total_slides
        once the bulk render finishes) WITHOUT touching its cursor or version:
        a same-deck metadata refresh is not a deck/cursor change, so it must
        not re-version."""
        with self._state_lock:
            st = self._meeting_states.setdefault(meeting_id, MeetingSlideState())
            st.meta = meta

    def _in_memory_deck_id(self, meeting_id: str) -> str | None:
        """In-memory active deck id for a meeting (None if never activated).

        Distinct from ``get_meeting_deck_id`` (which reads the on-disk pointer):
        this reflects only what THIS process has activated in memory, used by
        the pipeline's cancel path to decide whether a cancelled deck was ever
        made live for its meeting.
        """
        with self._state_lock:
            st = self._meeting_states.get(meeting_id)
            return st.deck_id if st is not None else None

    def get_slide_state(self, meeting_id: str) -> dict:
        """Snapshot of a meeting's live slide cursor, version, and deck id.

        ``deck_id`` resolves from the on-disk active_deck_id file so it survives
        a server restart; ``current_slide_index`` and ``slide_state_version``
        come from in-memory state (both 0 after a restart, or for a past meeting
        that has not been reviewed, matching the pre-refactor cursor behavior).
        Read-only: never creates or mutates state, so it is safe for past
        meetings and for the per-connection bootstrap snapshot.
        """
        deck_id = self.get_meeting_deck_id(meeting_id)
        with self._state_lock:
            st = self._meeting_states.get(meeting_id)
            index = st.current_slide_index if st is not None else 0
            version = st.slide_state_version if st is not None else 0
        return {
            "deck_id": deck_id,
            "current_slide_index": index,
            "slide_state_version": version,
        }

    def _slides_dir(self, meeting_id: str) -> Path:
        # Route through the privacy-aware resolver so slide artifacts land
        # in scratch (and get wiped) for ephemeral meetings.
        from meeting_scribe.runtime.ephemeral import meeting_root

        return meeting_root(meeting_id, self._meetings_dir) / "slides"

    def _deck_dir(self, meeting_id: str, deck_id: str) -> Path:
        return self._slides_dir(meeting_id) / deck_id

    def _active_deck_id_path(self, meeting_id: str) -> Path:
        return self._slides_dir(meeting_id) / "active_deck_id"

    def _read_active_deck_id(self, meeting_id: str) -> str | None:
        p = self._active_deck_id_path(meeting_id)
        if p.exists():
            return p.read_text().strip()
        return None

    def _write_active_deck_id(self, meeting_id: str, deck_id: str) -> None:
        """Atomic write of active_deck_id file."""
        p = self._active_deck_id_path(meeting_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(deck_id)
        tmp.rename(p)

    async def start_job(
        self,
        meeting_id: str,
        pptx_bytes: bytes,
        source_lang: str,
        target_lang: str,
        skip_language_detection: bool = False,
        upload_filename: str = "",
        monolingual: bool = False,
    ) -> str:
        """Start a new slide processing job. Returns the deck_id.

        Multi-deck behavior:
          * Each upload is content-hashed (sha256). If a previous deck for
            this same meeting has the SAME content hash AND is fully
            processed, we reactivate it instead of re-running the
            translation pipeline (cached translation reuse).
          * Old decks are no longer deleted on a new upload - they stay
            on disk so the user can switch back via the decks API.

        ``skip_language_detection`` pins the source/target pair as given
        and bypasses the auto-detect-and-swap logic.

        ``monolingual`` skips the translate / reinsert / render-translated
        stages end-to-end. The pipeline renders the original deck and
        jumps straight to ``complete`` - no translator is ever invoked.
        The flag is persisted on the deck's meta.json so the job still
        skips translation when resumed after a server restart.
        """
        import hashlib

        content_hash = hashlib.sha256(pptx_bytes).hexdigest()

        # Cache hit: a previously-completed deck on this meeting matches
        # the upload byte-for-byte → reactivate it without spending more
        # GPU on translation.
        for existing in self.list_decks(meeting_id):
            if (
                existing.get("content_hash") == content_hash
                and existing.get("stage") == "complete"
                and existing.get("deck_id")
            ):
                cached_id = existing["deck_id"]
                logger.info(
                    "Reusing cached deck %s for meeting %s (content hash match)",
                    cached_id,
                    meeting_id,
                )
                await self._activate_existing_deck(meeting_id, cached_id, existing)
                return cached_id

        deck_id = uuid.uuid4().hex

        # Cancel any in-flight job. We DON'T clear the active deck -
        # the previous deck stays on disk + remains pickable; the new
        # one will become active once it finishes activation.
        if self._current_task and not self._current_task.done():
            self._cancelled = True
            self._current_task.cancel()
            try:
                await self._current_task
            except asyncio.CancelledError, Exception:
                pass

        self._cancelled = False
        self._current_task = asyncio.create_task(
            self._run_pipeline(
                meeting_id,
                deck_id,
                pptx_bytes,
                source_lang,
                target_lang,
                skip_language_detection=skip_language_detection,
                content_hash=content_hash,
                upload_filename=upload_filename,
                monolingual=monolingual,
            ),
            name=f"slide-job-{deck_id[:8]}",
        )

        return deck_id

    async def _activate_existing_deck(
        self,
        meeting_id: str,
        deck_id: str,
        meta: dict,
    ) -> None:
        """Make a previously-processed deck the active one for viewers.

        No re-translation. Just flips the active_deck_id pointer + tells
        connected viewers to switch to this deck.
        """
        self._write_active_deck_id(meeting_id, deck_id)
        # Mutate ONLY this meeting's state (+ version) under the lock, then
        # broadcast outside it. Reviewing a PAST meeting's deck lands here too,
        # and keying by meeting_id is what stops it from re-versioning or
        # re-bounding the LIVE meeting. Deck activation resets the cursor to 0;
        # current_slide_index is carried on the event so a consumer adopts it
        # and never reuses the previous deck's cursor.
        version = self._activate_state(meeting_id, deck_id, meta)
        await self._broadcast_fn(
            {
                "type": "slide_deck_changed",
                "meeting_id": meeting_id,
                "deck_id": deck_id,
                "slide_state_version": version,
                "current_slide_index": 0,
                "total_slides": meta.get("total_slides", 0),
            }
        )
        await self._broadcast_fn(
            {
                "type": "slide_job_progress",
                "deck_id": deck_id,
                "stage": "complete",
                "progress": None,
                "from_cache": True,
            }
        )

    def advance_slide(self, meeting_id: str, index: int) -> tuple[bool, int]:
        """Set the current slide index for a SPECIFIC meeting.

        Returns ``(ok, slide_state_version)``. Bounds are validated against
        THAT meeting's deck (never a global singleton), and the version bump
        happens under the same lock as the cursor write so every cursor move is
        strictly orderable against every deck activation for the meeting.
        ``ok`` is False (with the meeting's unchanged version) when the meeting
        has no active deck state or ``index`` is out of range.
        """
        with self._state_lock:
            st = self._meeting_states.get(meeting_id)
            if st is None:
                return False, 0
            if index < 0 or index >= st.total_slides:
                return False, st.slide_state_version
            st.current_slide_index = index
            st.slide_state_version += 1
            return True, st.slide_state_version

    def clear_active_state(self, meeting_id: str) -> None:
        """Forget the in-memory slide state for ``meeting_id`` WITHOUT deleting
        artifacts.

        Use at the end of a meeting (finalize/stop) - slides become part of
        the meeting record, viewable from the past-meeting view, so we keep the
        on-disk artifacts (deck tree + active_deck_id pointer) and just drop the
        runtime cursor/version. Scoped to the one meeting so a concurrent
        past-meeting review of a DIFFERENT meeting is left untouched.
        """
        with self._state_lock:
            self._meeting_states.pop(meeting_id, None)

    def cleanup_meeting(self, meeting_id: str) -> None:
        """Delete ALL slide artifacts for a meeting (destructive).

        Use only when the meeting itself is being cancelled/discarded
        (cancel-empty path, manual delete) - not at normal finalize, where
        slides should persist as part of the meeting record.
        """
        slides_dir = self._slides_dir(meeting_id)
        if slides_dir.exists():
            shutil.rmtree(slides_dir, ignore_errors=True)
            logger.info("Cleaned up slides for meeting %s", meeting_id)
        self.clear_active_state(meeting_id)

    def _cleanup_deck(self, meeting_id: str, deck_id: str, *, was_active: bool) -> None:
        """Clean up a single deck directory."""
        if was_active:
            # Don't delete active deck - wait for replacement
            return
        deck_dir = self._deck_dir(meeting_id, deck_id)
        if deck_dir.exists():
            shutil.rmtree(deck_dir, ignore_errors=True)
            logger.info("Cleaned up cancelled deck %s", deck_id)

    def get_metadata(self, meeting_id: str) -> dict | None:
        """Active deck metadata for a meeting, with its live cursor layered in.

        Deck id resolves from disk (survives restart) via
        ``get_meeting_deck_id``; the cursor comes from in-memory per-meeting
        state (0 after a restart or for an unreviewed past meeting). Never
        mutates state, so it is safe for any meeting, live or past.
        """
        deck_id = self.get_meeting_deck_id(meeting_id)
        if not deck_id:
            return None

        meta_path = self._deck_dir(meeting_id, deck_id) / "meta.json"
        if not meta_path.exists():
            return None

        try:
            meta = json.loads(meta_path.read_text())
        except Exception:
            return None
        meta["current_slide_index"] = self.get_slide_state(meeting_id)["current_slide_index"]
        return meta

    def get_meeting_deck_id(self, meeting_id: str) -> str | None:
        """Read the active_deck_id file for a specific meeting.

        Reads only the on-disk pointer, never any in-memory per-meeting state,
        so it is safe to call for past meetings without disturbing the live
        recording's slide state. The on-disk pointer is what makes deck
        identity survive a server restart.
        """
        try:
            p = self._active_deck_id_path(meeting_id)
        except ValueError:
            # Invalid / traversal meeting id (meeting_root rejects it). Every
            # slide path getter funnels through here, so returning None makes
            # the file routes answer 404 instead of building a path or 500ing.
            return None
        if p.exists():
            try:
                return p.read_text().strip() or None
            except Exception:
                return None
        return None

    def get_slide_image_path(
        self,
        meeting_id: str,
        index: int,
        translated: bool = False,
    ) -> Path | None:
        """Get path to a slide PNG. Works for past meetings too - looks up
        the deck for the SPECIFIC meeting, not the singleton active deck."""
        deck_id = self.get_meeting_deck_id(meeting_id)
        if not deck_id:
            return None
        deck_dir = self._deck_dir(meeting_id, deck_id)
        subdir = "translated" if translated else "original"
        path = deck_dir / subdir / f"slide_{index + 1:03d}.png"
        if path.exists():
            return path
        return None

    def get_original_pdf_path(self, meeting_id: str) -> Path | None:
        """Get path to the original PDF for lossless source viewing."""
        deck_id = self.get_meeting_deck_id(meeting_id)
        if not deck_id:
            return None
        deck_dir = self._deck_dir(meeting_id, deck_id)
        path = deck_dir / "original" / "original.pdf"
        if path.exists():
            return path
        return None

    def get_source_pptx_path(self, meeting_id: str) -> Path | None:
        """Get path to the original uploaded PPTX for OnlyOffice viewer."""
        deck_id = self.get_meeting_deck_id(meeting_id)
        if not deck_id:
            return None
        deck_dir = self._deck_dir(meeting_id, deck_id)
        path = deck_dir / "source.pptx"
        if path.exists():
            return path
        return None

    def get_translated_pdf_path(self, meeting_id: str) -> Path | None:
        """Path to the lossless PDF render of the deck with translated
        text reinserted. Lives at ``{deck_dir}/translated/original.pdf``
        because ``convert_pptx_to_images`` writes a literal ``original.pdf``
        regardless of input - the path is named after the LO output, not
        the source.

        Absent for monolingual decks, and for express-only decks whose
        post-express bulk render hasn't completed yet.
        """
        deck_id = self.get_meeting_deck_id(meeting_id)
        if not deck_id:
            return None
        deck_dir = self._deck_dir(meeting_id, deck_id)
        path = deck_dir / "translated" / "original.pdf"
        if path.exists():
            return path
        return None

    def get_meeting_deck_meta(self, meeting_id: str) -> dict | None:
        """Read the meta.json for a specific meeting's deck WITHOUT touching
        the singleton active_deck_id. Returns None if no slides exist for
        this meeting. Includes the resolved deck_id for caller convenience.
        """
        deck_id = self.get_meeting_deck_id(meeting_id)
        if not deck_id:
            return None
        meta_path = self._deck_dir(meeting_id, deck_id) / "meta.json"
        if not meta_path.exists():
            return None
        try:
            data = json.loads(meta_path.read_text())
            data["deck_id"] = deck_id
            return data
        except Exception:
            return None

    def list_decks(self, meeting_id: str) -> list[dict]:
        """List every deck on disk for this meeting, newest first.

        Each entry is the deck's meta.json with ``deck_id`` injected
        (the dirname is authoritative - the in-meta deck_id field can
        be stale from the validation phase). Used by the deck switcher
        UI and by the cache-hit path on new uploads.
        """
        slides_root = self._slides_dir(meeting_id)
        if not slides_root.exists():
            return []
        active = self.get_meeting_deck_id(meeting_id)
        out: list[dict] = []
        for child in slides_root.iterdir():
            if not child.is_dir():
                continue
            meta_path = child / "meta.json"
            if not meta_path.exists():
                continue
            try:
                meta = json.loads(meta_path.read_text())
            except Exception:
                continue
            meta["deck_id"] = child.name  # dirname is the source of truth
            meta["is_active"] = child.name == active
            out.append(meta)

        # Newest first by completed_at if present, else mtime
        def _sort_key(m: dict) -> str:
            return m.get("completed_at") or m.get("started_at") or ""

        out.sort(key=_sort_key, reverse=True)
        return out

    async def set_active_deck(self, meeting_id: str, deck_id: str) -> dict | None:
        """Make ``deck_id`` the active deck for ``meeting_id``.

        Validates the deck exists on disk. Broadcasts a
        ``slide_deck_changed`` event so connected viewers switch over
        without a manual reload. Returns the activated deck's meta or
        None if the deck wasn't found.
        """
        deck_dir = self._deck_dir(meeting_id, deck_id)
        meta_path = deck_dir / "meta.json"
        if not meta_path.exists():
            return None
        try:
            meta = json.loads(meta_path.read_text())
        except Exception:
            return None
        meta["deck_id"] = deck_id
        await self._activate_existing_deck(meeting_id, deck_id, meta)
        return meta
