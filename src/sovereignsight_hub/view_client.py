"""Read the meeting-scribe view WS and turn it into deduped DisplayLines.

Order of operations, per the plan:

1. DONE-filter FIRST: keep only ``is_final`` events whose ``translation.status``
   is ``done`` (:func:`sovereignsight_hub.models.event_qualifies`). Nothing else
   ever reaches dedupe or the glasses.
2. Dedupe by ``(segment_id, revision, original, translation)``.
3. On connect the WS replays up to 500 journal lines; collapse that backlog to
   the single newest completed segment (idle-gap marks the replay done), then go
   live and forward each new qualifying line immediately.

``emit`` is a plain sync callback (the sidecar wires it to a drop-oldest enqueue),
so this reader never awaits the Bluetooth writer and can never be stalled by it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable

from .models import (
    DisplayLine,
    LensMeetingMeta,
    event_qualifies,
    parse_glasses_brightness,
    parse_glasses_volume,
    parse_language_pair,
    parse_lens_display_mode,
    parse_meeting_end,
    parse_meeting_meta,
    parse_presentation_meta,
    parse_presentation_mode_changed,
    parse_slide_change,
    parse_slide_deck_changed,
    parse_slide_notes_ready,
    to_display_line,
)

logger = logging.getLogger(__name__)


class ViewClient:
    """Filter + dedupe + catch-up over a stream of raw view WS text frames."""

    def __init__(
        self,
        *,
        emit: Callable[[DisplayLine], None],
        catchup_idle_s: float = 0.4,
        max_catchup_s: float = 3.0,
        dedupe_history: int = 2048,
        on_pair: Callable[[tuple[str, str]], None] | None = None,
        on_meta: Callable[[LensMeetingMeta], None] | None = None,
        on_meeting_end: Callable[[], None] | None = None,
        on_display_mode: Callable[[str], None] | None = None,
        on_brightness: Callable[[int], None] | None = None,
        on_volume: Callable[[int], None] | None = None,
        on_meeting_meta: Callable[[dict], None] | None = None,
        on_slide: Callable[[dict], None] | None = None,
        on_slide_deck: Callable[[dict], None] | None = None,
        on_presentation: Callable[[dict], None] | None = None,
        on_notes_ready: Callable[[dict], None] | None = None,
        first_connect: bool = True,
        last_emitted_seq: int | None = None,
    ) -> None:
        self._emit = emit
        self._catchup_idle_s = catchup_idle_s
        # Hard cap on the catch-up window. The idle-gap heuristic (flush the
        # journal replay once the stream goes quiet for catchup_idle_s) never
        # fires during active speech, when mic_level + speaker_pulse frames stream
        # continuously with no gap, which pins the reader in catch-up forever and
        # starves the lens. Bounding catch-up by wall-clock guarantees the switch
        # to live forwarding even under a busy stream.
        self._max_catchup_s = max_catchup_s
        self._dedupe_history = dedupe_history
        # Sink for the meeting's active language pair, extracted from the
        # meeting_started / meeting_meta_changed control frames on the same
        # stream. The sidecar wires this to reconfigure the lens slot assignment
        # (Phase 2b). None here means nobody cares about the pair (plain reader
        # tests); pair frames are then just skipped, not counted as filtered.
        self._on_pair = on_pair
        # Sink for the FROZEN privacy triple (instance_id, meeting_id, ephemeral)
        # the server stamps on the meeting_started / meeting_meta control frames.
        # The lens capture path reads it here and never re-derives the flag, so a
        # meeting's frames land where the server's start-time decision said.
        self._on_meta = on_meta
        # Sink for a terminal/idle signal (meeting_stopped / meeting_cancelled /
        # an idle reconnect snapshot). The lens capture path stops + clears its
        # frames here so an ended meeting is never captured or served.
        self._on_meeting_end = on_meeting_end
        # Sink for the lens display mode (both / en / ja), carried on the
        # lens_display_mode_changed control frame and on the meta snapshots. The
        # sidecar re-renders the last line in the new mode. None here means the
        # reader ignores the mode (plain reader tests).
        self._on_display_mode = on_display_mode
        # Sinks for the lens brightness/volume (0-100), carried on their own
        # dedicated control frames. Unlike the display mode there is no meta
        # snapshot carrier: neither is reissued on reconnect (both persist on
        # the glasses hardware), so these frames only ever arrive live. None
        # here means the reader ignores them (plain reader tests).
        self._on_brightness = on_brightness
        self._on_volume = on_volume
        # Presentation teleprompter sinks (slide + presentation-mode control
        # frames on the same view stream). ``on_meeting_meta`` carries the
        # per-connection snapshot's slide/presentation identity (bootstrap +
        # recovery); ``on_slide`` / ``on_slide_deck`` track the live cursor and
        # deck swaps; ``on_presentation`` toggles the 2+2 layout; ``on_notes_ready``
        # invalidates the cached speaker notes. None here means the reader ignores
        # them (plain reader tests), never counting them as filtered transcript.
        self._on_meeting_meta = on_meeting_meta
        self._on_slide = on_slide
        self._on_slide_deck = on_slide_deck
        self._on_presentation = on_presentation
        self._on_notes_ready = on_notes_ready
        # First connect vs reconnect (Phase 3). On the FIRST connect the journal
        # replay is collapsed to the single newest line (no history wanted at
        # bring-up). On a RECONNECT (WS flap) the replay is instead forwarded from
        # just after the last line already shown, so the completed lines between
        # the last-shown one and the newest are not silently dropped. The floor is
        # the last seq emitted before this (re)connect; only backlog lines newer
        # than it are forwarded.
        self._first_connect = first_connect
        self._backlog_seq_floor = last_emitted_seq
        self._seen: OrderedDict[tuple, None] = OrderedDict()
        self.emitted = 0
        self.filtered_out = 0
        self.deduped = 0
        # Backlog lines forwarded on a reconnect catch-up (0 on a first connect).
        self.forwarded = 0

    def _mark(self, key: tuple) -> None:
        self._seen[key] = None
        self._seen.move_to_end(key)
        while len(self._seen) > self._dedupe_history:
            self._seen.popitem(last=False)

    def _parse(self, text: str) -> DisplayLine | None:
        try:
            obj = json.loads(text)
        except ValueError, TypeError:
            return None  # pings / non-JSON text frames
        # A control frame is not a display line: surface a terminal/idle signal,
        # the active meta, and/or the language pair (so the sidecar can gate
        # capture + re-pin slots) and stop. Checked before the DONE-filter
        # because a control frame has no is_final/translation and would otherwise
        # miscount as a filtered event. A meeting_started frame is meta + pair.
        end = parse_meeting_end(obj)
        meta = parse_meeting_meta(obj)
        pair = parse_language_pair(obj)
        display_mode = parse_lens_display_mode(obj)
        brightness = parse_glasses_brightness(obj)
        volume = parse_glasses_volume(obj)
        presentation_meta = parse_presentation_meta(obj)
        slide = parse_slide_change(obj)
        slide_deck = parse_slide_deck_changed(obj)
        presentation = parse_presentation_mode_changed(obj)
        notes_ready = parse_slide_notes_ready(obj)
        if (
            end
            or meta is not None
            or pair is not None
            or display_mode is not None
            or brightness is not None
            or volume is not None
            or presentation_meta is not None
            or slide is not None
            or slide_deck is not None
            or presentation is not None
            or notes_ready is not None
        ):
            # meeting_end runs FIRST so the meta adoption below re-seeds onto a
            # cleared slate (an idle snapshot both ends the meeting and carries the
            # current global presentation mode).
            if end and self._on_meeting_end is not None:
                self._on_meeting_end()
            if meta is not None and self._on_meta is not None:
                self._on_meta(meta)
            if pair is not None and self._on_pair is not None:
                self._on_pair(pair)
            if display_mode is not None and self._on_display_mode is not None:
                self._on_display_mode(display_mode)
            if brightness is not None and self._on_brightness is not None:
                self._on_brightness(brightness)
            if volume is not None and self._on_volume is not None:
                self._on_volume(volume)
            if presentation_meta is not None and self._on_meeting_meta is not None:
                self._on_meeting_meta(presentation_meta)
            if slide is not None and self._on_slide is not None:
                self._on_slide(slide)
            if slide_deck is not None and self._on_slide_deck is not None:
                self._on_slide_deck(slide_deck)
            if presentation is not None and self._on_presentation is not None:
                self._on_presentation(presentation)
            if notes_ready is not None and self._on_notes_ready is not None:
                self._on_notes_ready(notes_ready)
            return None
        if not event_qualifies(obj):
            self.filtered_out += 1
            return None
        return to_display_line(obj)

    async def consume(self, source: AsyncIterator[str]) -> None:
        """Drive the reader loop over an async iterator of text frames.

        Returns when the source is exhausted (WS closed). Catch-up state is
        flushed on the first idle gap or on source end, whichever comes first.

        A dedicated pump task owns the source iteration and feeds an internal
        queue; the loop below reads that queue with an idle-gap timeout. This
        keeps the timeout from ever cancelling the source's own ``__anext__``
        (which would corrupt an async generator or the websockets iterator).
        """
        internal: asyncio.Queue[str] = asyncio.Queue()
        sentinel = object()

        async def _pump() -> None:
            try:
                async for text in source:
                    await internal.put(text)
            finally:
                await internal.put(sentinel)  # type: ignore[arg-type]

        pump = asyncio.create_task(_pump(), name="view-pump")
        catchup = True
        catchup_deadline = time.monotonic() + self._max_catchup_s
        # Backlog accumulated during catch-up. On a first connect only the newest
        # line matters (the rest is collapsed); on a reconnect the whole backlog is
        # kept so the tail after the last-shown line can be forwarded in order.
        backlog: list[DisplayLine] = []
        try:
            while True:
                timeout = self._catchup_idle_s if catchup else None
                try:
                    item = await asyncio.wait_for(internal.get(), timeout=timeout)
                except TimeoutError:
                    # Idle gap: the journal replay is done. Flush the catch-up
                    # backlog, then switch to live forwarding.
                    catchup = False
                    self._flush_catchup(backlog)
                    backlog = []
                    continue
                if item is sentinel:
                    if catchup:
                        self._flush_catchup(backlog)
                    return
                # A continuous live stream (mic_level / speaker_pulse during active
                # speech) never leaves an idle gap, so also end catch-up once the
                # max wall-clock window elapses, flushing before this item is
                # handled live. Without this the lens is starved for the whole
                # meeting whenever someone is actually talking.
                if catchup and time.monotonic() >= catchup_deadline:
                    catchup = False
                    self._flush_catchup(backlog)
                    backlog = []
                line = self._parse(item)
                if line is None:
                    continue
                if catchup:
                    # Mark every backlog key so it never re-emits on the live path.
                    self._mark(line.dedupe_key)
                    backlog.append(line)
                    continue
                if line.dedupe_key in self._seen:
                    self.deduped += 1
                    continue
                self._mark(line.dedupe_key)
                self._emit(line)
                self.emitted += 1
        finally:
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pump

    def _flush_catchup(self, backlog: list[DisplayLine]) -> None:
        """Emit the catch-up backlog per the first-connect vs reconnect policy.

        First connect: collapse to the single newest line (bring-up shows just the
        current line, not a wall of history). Reconnect: forward every backlog line
        whose ``seq`` is newer than the last one already shown, in order, so a WS
        flap does not drop the completed lines in between. When there is no seq
        floor to compare against (nothing was shown before, or the backlog carries
        no seq) we fall back to the newest-only collapse rather than replay the
        whole journal.
        """
        if not backlog:
            return
        if self._first_connect or self._backlog_seq_floor is None:
            self._emit(backlog[-1])
            self.emitted += 1
            return
        floor = self._backlog_seq_floor
        for line in backlog:
            if line.seq is None or line.seq <= floor:
                continue
            self._emit(line)
            self.emitted += 1
            self.forwarded += 1


async def websocket_text_source(url: str) -> AsyncIterator[str]:
    """Yield text frames from the meeting-scribe view WS (lazy websockets import).

    Bytes frames (if any) are decoded utf-8, ignoring undecodable ones. Import is
    deferred so the pure reader logic and its tests need no websockets install.
    """
    import websockets

    async with websockets.connect(url, max_size=2**20) as ws:
        async for message in ws:
            if isinstance(message, bytes):
                try:
                    yield message.decode("utf-8")
                except UnicodeDecodeError:
                    continue
            else:
                yield message
