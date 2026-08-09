"""Presentation-teleprompter reader-path state for the display sidecar.

Split out of ``display_sidecar.py`` to keep that module under the file-size
ceiling. ``PresentationSidecarMixin`` is mixed into ``DisplaySidecar``, so every
``self`` here IS that sidecar: the mixin reads and mutates the slide/presentation
fields seeded in ``DisplaySidecar.__init__`` and calls its ``_enqueue`` /
``_ensure_server_control`` (all documented on ``DisplaySidecar``). It owns ONLY
the reader-path adopt-and-re-render half (plus the async notes fetch); the write
loop that turns a re-render intent into an enter/exit + a 2+2 block lives in the
core module and reads this state at drain time.

Every ``_apply_*`` handler is SYNC and mirrors ``_apply_display_mode``: it mutates
state and enqueues a re-render, and NEVER awaits the writer (the reader path must
never touch Bluetooth). Identity + monotonic versions gate every event so a
foreign meeting's or an out-of-order frame is dropped.
"""

from __future__ import annotations

import asyncio

from .models import LensMeetingMeta

# A bare re-render intent: a slide/note/presentation change with no new
# translation still has to reach the write loop so the lens re-renders from
# current state. It rides the SAME bounded drop-oldest queue as a real
# DisplayLine (so state changes and captions share one ordered path), and the
# write loop reads the current sidecar state at drain time rather than anything
# carried on the sentinel, so a stale intent superseded by newer state is a
# harmless no-op.
_RERENDER = object()


class PresentationSidecarMixin:
    """Adopt slide/presentation control frames and drive the notes fetch."""

    def _adopt_active_meeting(self, meta: LensMeetingMeta) -> None:
        """Adopt the active meeting id (meeting_started AND meeting_meta) + seed capture.

        Wired to ``on_meta`` alongside the capture coordinator, because the
        sidecar is long-lived and connects BEFORE any meeting: a meeting that
        STARTS mid-connection is announced by ``meeting_started``, which carries
        the active id but no ``presentation_version``, so the richer snapshot
        handler alone would never see it and every slide/presentation event for
        the live meeting would be gated out by the id check.

        On a CHANGE to a new meeting id, reset the PER-MEETING slide state so the
        new meeting's events (whose ``slide_state_version`` starts at 1) are
        accepted rather than mistaken for stale ones. The GLOBAL presentation mode
        + version are deliberately kept: ``SETTINGS_PRESENTATION_VERSION`` is a
        server-wide settings counter, not per-meeting, so it must persist across a
        meeting change (kept current by the connect snapshot + version'd
        ``presentation_mode_changed`` events). The ``meeting_meta`` snapshot, which
        fires this too, then layers the authoritative slide index + presentation
        state on top (its handler runs right after this on the same frame).
        """
        self.coordinator.set_meeting(meta)
        if meta.meeting_id == self._meeting_id:
            return
        self._meeting_id = meta.meeting_id
        self._deck_id = None
        self._current_slide = 0
        self._notes_cache = None
        self._current_note = None
        self._slide_state_version = 0

    def _apply_meeting_meta(self, meta: dict) -> None:
        """Adopt the per-connection slide/presentation snapshot authoritatively.

        This is bootstrap + recovery: a fresh or reconnecting sidecar learns the
        live meeting, deck, slide cursor, and presentation mode from the snapshot
        without waiting for the next change frame. Adopted unconditionally (no
        version gate) because the snapshot is the source of truth on (re)connect.
        A deck that differs from the one held invalidates the cached notes and
        schedules a fetch so the note for the current slide can render.
        """
        self._meeting_id = meta["meeting_id"]
        deck_changed = meta["deck_id"] != self._deck_id
        self._deck_id = meta["deck_id"]
        if deck_changed:
            self._notes_cache = None
            self._current_note = None
        self._current_slide = meta["current_slide_index"]
        self._slide_state_version = meta["slide_state_version"]
        self._presentation_on = meta["presentation_mode"]
        self._presentation_version = meta["presentation_version"]
        if self._notes_cache is not None:
            self._refresh_current_note()
        elif self._meeting_id and self._deck_id:
            self._schedule_notes_fetch()
        self._enqueue_rerender()

    def _apply_slide_change(self, slide: dict) -> None:
        """Adopt a live cursor move, gated by meeting + monotonic slide version.

        Ignores a foreign meeting or a non-increasing version (an out-of-order or
        replayed event). On adopt it sets the current note from the cached deck
        notes when present, else schedules a fetch, then re-renders.
        """
        if slide["meeting_id"] != self._meeting_id:
            return
        if slide["slide_state_version"] <= self._slide_state_version:
            return
        self._current_slide = slide["slide_index"]
        self._slide_state_version = slide["slide_state_version"]
        if self._notes_cache is not None:
            self._refresh_current_note()
        else:
            self._schedule_notes_fetch()
        self._enqueue_rerender()

    def _apply_slide_deck_changed(self, deck: dict) -> None:
        """Adopt a deck swap atomically: deck id, reset cursor, version, notes.

        Ignores a foreign meeting or a non-increasing version. The deck id, the
        event's ``current_slide_index`` (the reset cursor), and the version are
        adopted together so a consumer never mixes the new deck with the old
        cursor; the cached notes are invalidated and a fresh fetch scheduled.
        """
        if deck["meeting_id"] != self._meeting_id:
            return
        if deck["slide_state_version"] <= self._slide_state_version:
            return
        self._deck_id = deck["deck_id"]
        self._current_slide = deck["current_slide_index"]
        self._slide_state_version = deck["slide_state_version"]
        self._notes_cache = None
        self._current_note = None
        self._schedule_notes_fetch()
        self._enqueue_rerender()

    def _apply_presentation_mode(self, pres: dict) -> None:
        """Adopt a presentation-mode toggle, gated by meeting + monotonic version.

        Ignores a mismatched meeting (both None tolerated, since the global toggle
        with no live meeting carries meeting_id None) or a non-increasing version.
        The write loop performs the enter/exit transition on the next drain.
        """
        if pres["meeting_id"] != self._meeting_id:
            return
        if pres["version"] <= self._presentation_version:
            return
        self._presentation_on = pres["presentation_mode"]
        self._presentation_version = pres["version"]
        self._enqueue_rerender()

    def _apply_slide_notes_ready(self, notes_ready: dict) -> None:
        """Invalidate the cached notes and refetch (notes finished (re)extracting).

        A signal for a foreign meeting is ignored so it can never wipe the notes
        held for the current one.
        """
        if notes_ready["meeting_id"] is not None and notes_ready["meeting_id"] != self._meeting_id:
            return
        self._notes_cache = None
        self._schedule_notes_fetch()

    def _apply_meeting_end(self) -> None:
        """Clear the meeting + slide state on a terminal/idle signal.

        Also clears the capture coordinator's meeting (the prior on_meeting_end
        wiring), so an ended meeting is neither captured nor teleprompted. The
        version floors are deliberately left monotonic: the next meeting_meta
        snapshot re-adopts them authoritatively, and presentation_version is a
        global (not per-meeting) counter that must never roll back.
        """
        self.coordinator.clear_meeting()
        self._meeting_id = None
        self._deck_id = None
        self._notes_cache = None
        self._current_note = None
        self._current_slide = None

    def _note_at(self, index: int) -> str:
        """The cached speaker note at ``index``, bounds-checked ("" if out of range)."""
        notes = self._notes_cache
        if notes is None or not 0 <= index < len(notes):
            return ""
        return notes[index]

    def _refresh_current_note(self) -> None:
        """Recompute the current note from the cache + cursor ("" when unknown)."""
        self._current_note = (
            self._note_at(self._current_slide) if self._current_slide is not None else ""
        )

    def _schedule_notes_fetch(self) -> None:
        """Spawn a generation- + deck-guarded notes fetch (reader path, sync).

        Bumps the generation so a still-in-flight earlier fetch is superseded,
        captures the (meeting_id, deck_id, generation) at schedule time, and
        tracks the task like the brightness/volume control tasks so it is not
        garbage-collected mid-flight. A no-op with no active meeting.
        """
        meeting_id = self._meeting_id
        deck_id = self._deck_id
        if not meeting_id:
            return
        self._notes_generation += 1
        generation = self._notes_generation
        task = asyncio.create_task(self._fetch_notes(meeting_id, deck_id, generation))
        self._control_tasks.add(task)
        task.add_done_callback(self._control_tasks.discard)

    async def _fetch_notes(self, meeting_id: str, deck_id: str | None, generation: int) -> None:
        """GET the admin-only slide notes and adopt them if still current.

        Applies ONLY when the captured generation is still the newest AND the
        response's meeting/deck match the pair currently held, so a fetch that
        raced a deck switch (its result is for the old deck) is dropped rather
        than shown under the new one. On adopt it caches the notes, refreshes the
        current note, and enqueues a re-render.
        """
        client = self._ensure_server_control()
        response = await client.get_json(f"/api/meetings/{meeting_id}/slides/notes")
        if response is None:
            return
        if generation != self._notes_generation:
            return
        if (
            response.get("meeting_id") != self._meeting_id
            or response.get("deck_id") != self._deck_id
        ):
            return
        notes = response.get("notes")
        if not isinstance(notes, list):
            return
        self._notes_cache = [str(note) for note in notes]
        self._refresh_current_note()
        self._enqueue_rerender()

    def _enqueue_rerender(self) -> None:
        """Enqueue a bare re-render intent so a state change reaches the write loop."""
        self._enqueue(_RERENDER)

    def _presentation_bottom(self) -> str:
        """The display-mode-appropriate translation text for the block's bottom slot.

        Mirrors the writer's ``_text_for_mode`` column selection but off the
        sidecar's own placed ``_last_line`` (the writer surface the sidecar drives
        does not expose that helper): "both" shows the translation column, a
        single-language mode shows that language's text, and nothing shown yet is
        "" so the note can render before the first transcript line.
        """
        line = self._last_line
        if line is None:
            return ""
        mode = self._display_mode
        if mode != "both" and self._pair is not None and mode == self._pair[0]:
            return line.original
        return line.translation
