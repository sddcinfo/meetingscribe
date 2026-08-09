"""The decoupled display service: view WS reader + serialized BT writer.

Two asyncio tasks joined by a bounded queue:

* the reader (:class:`ViewClient`) filters/dedupes and enqueues DisplayLines with
  drop-oldest backpressure, so it never awaits Bluetooth;
* the writer drains the queue and pushes each line to the lens, one at a time.

A hung or slow writer only ever costs queued lines (oldest dropped), never the
reader. The reader reconnects the WS with backoff; on each reconnect the
ViewClient's catch-up collapses the replayed journal to the newest completed
segment.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
import time
from collections.abc import AsyncIterator, Callable

from . import battery_status, lens_store
from .config import DisplaySidecarConfig
from .display_sidecar_presentation import _RERENDER, PresentationSidecarMixin
from .lens_capture import LensCaptureCoordinator
from .models import DisplayLine, place_bilingual
from .sink_keepalive import SinkKeepalive
from .translate_writer import GlassesTranslateWriter
from .view_client import ViewClient, websocket_text_source

logger = logging.getLogger(__name__)

# Battery bring-up burst: the glasses emit GLASSES_STATE within ~1s of ch5
# connect, so a few quick drains right after the writer opens catch it instead
# of waiting out the full steady interval for the first reading.
_BATTERY_BRINGUP_DRAINS = 6
_BATTERY_BRINGUP_INTERVAL_S = 0.2


def _device_touch_enabled() -> bool:
    """Prod-only gate for anything that reads/writes the REAL ch5 session:
    the GO3 button reader + dispatch, and battery telemetry polling.

    Mirrors ``glasses_display._glasses_watchdog_enabled``: the dev sidecar shares
    the operator's session and would drive the REAL glasses, and dev must never
    touch the device. Disabled when ``SCRIBE_INSTANCE=dev`` OR the device-touch
    fence ``SCRIBE_DEV_NO_DEVICE_TOUCH=1`` is set, so the reader/dispatch/poll is
    a no-op there and only production touches the glasses.
    """
    if os.environ.get("SCRIBE_INSTANCE") == "dev":
        return False
    return os.environ.get("SCRIBE_DEV_NO_DEVICE_TOUCH") != "1"


class SidecarWorkerDied(RuntimeError):
    """A supervised sidecar worker (BT writer or lens capture) exited unexpectedly.

    Raised out of :meth:`DisplaySidecar.run` so the process exits nonzero and the
    unit's ``Restart=on-failure`` restarts it. Without supervision a worker could
    die while the reader reconnects forever: the unit stays ACTIVE, captions stop,
    and a systemd-only watchdog never notices (the exact active-unit-hiding-a-dead-
    lens case). Shutdown cancellation is NOT a death and never raises this.
    """


class DisplaySidecar(PresentationSidecarMixin):
    """Own the queue, the writer task, the reconnecting reader, and lens capture.

    The presentation-teleprompter reader path (adopting slide/presentation control
    frames + the async notes fetch) lives in :class:`PresentationSidecarMixin`; the
    write loop below turns its re-render intents into enter/exit + 2+2 blocks.
    """

    def __init__(
        self,
        cfg: DisplaySidecarConfig,
        writer: GlassesTranslateWriter,
        *,
        source_factory: Callable[[], AsyncIterator[str]] | None = None,
        coordinator: LensCaptureCoordinator | None = None,
        keepalive: SinkKeepalive | None = None,
    ) -> None:
        self.cfg = cfg
        self.writer = writer
        self._source_factory = source_factory or (lambda: websocket_text_source(cfg.view_ws_url))
        # Holds the glasses A2DP transport open so a suspend/re-acquire banner
        # never covers the lens mid-caption. None on the dry-run / run_once path
        # (never built there); ``run`` builds the real one when enabled. Every
        # lens send in the write loop gates on ``keepalive.ready`` when it is set.
        self.keepalive = keepalive
        # Long-lived metric aggregates. A fresh ViewClient is built every
        # reconnect (its counters reset each time), so fold each closed vc's
        # counters into these running totals and keep a handle to the live one;
        # metrics_snapshot() = folded totals + the live vc's current values. The
        # coordinator reads that snapshot into the health record so a stable
        # meeting surfaces real counters, not just a delivery age.
        self._current_vc: ViewClient | None = None
        self._agg_emitted = 0
        self._agg_forwarded = 0
        self._agg_filtered_out = 0
        self._agg_deduped = 0
        # Wall-clock of the last qualified line handed toward the queue and the
        # last line the writer attempted to send, so the coordinator can tell a
        # quiet meeting (idle) from a stalled writer.
        self._last_qualified_ts: float | None = None
        self._last_attempt_ts: float | None = None
        # The lens capture coordinator tracks the authoritative meeting meta (for
        # the memory-backed frame directory), records delivered lines, schedules
        # captures, and owns the frame directory lifecycle. Capture timing is
        # driven by the write loop below (translation-priority), not a side task.
        self.coordinator = coordinator or LensCaptureCoordinator(
            writer,
            runtime_root=cfg.lens_runtime_root or str(lens_store.runtime_root()),
            enabled=cfg.capture_enabled,
            interval_s=cfg.capture_interval_s,
            capture_deadline_s=cfg.capture_deadline_s,
            ring_size=cfg.lens_ring_size,
            metrics_provider=self.metrics_snapshot,
        )
        self.queue: asyncio.Queue[DisplayLine | object] = asyncio.Queue(maxsize=cfg.queue_maxsize)
        self.dropped = 0
        # Deepest the queue ever got: a high-water near queue_maxsize means the
        # writer is falling behind the reader and the drop-oldest shedding is
        # active. Surfaced alongside ``dropped`` in the reconnect status log.
        self.queue_high_water = 0
        # Reconnect bookkeeping (Phase 3). ``_connected_once`` flips after the
        # first ViewClient is built so every later reconnect forwards its backlog
        # tail instead of collapsing it; ``_last_emitted_seq`` is the seq of the
        # newest line handed to the lens so far, the floor a reconnect forwards
        # from. Both persist across the reconnect loop (the ViewClient is rebuilt
        # each connect and cannot carry this itself).
        self._connected_once = False
        self._last_emitted_seq: int | None = None
        # The meeting's active language pair, as an ordered (a, b) tuple with `a`
        # pinned to the lens original slot and `b` to the translation slot. None
        # until the first meeting_started / meeting_meta_changed frame delivers
        # it; while None, lines pass through in raw ASR order (the pre-Phase-2b
        # behavior), so a sidecar that attaches mid-meeting before any pair frame
        # still shows content rather than blanking. The writer's own open() sends
        # the config pair to the glasses as the boot-time translation setting.
        self._pair: tuple[str, str] | None = None
        # Lines dropped because their target language is outside the active pair
        # (an optional fan-out to a third language): counted, never shown.
        self.filtered_nonpair = 0
        # The lens display filter (both / en / ja). The queue always holds the
        # CANONICAL bilingual line; the single-column filter is applied at send
        # time in the writer (from one mode snapshot) so a mid-drain flip can
        # never mismatch content and caption mode. "both" until a control frame
        # says otherwise.
        self._display_mode = "both"
        # The last line handed to the writer, kept so a mode change can re-render
        # it in the new mode even during silence (no new speech to trigger a
        # send). Holds the PLACED line (fixed slots), so the writer re-derives the
        # single-column content from it.
        self._last_line: DisplayLine | None = None
        # In-flight brightness/volume writer calls scheduled by the reader path
        # (see _apply_brightness/_apply_volume). The writer methods are async
        # (a real ch5 write), so unlike set_display_mode they cannot be called
        # synchronously; tracked here only so the task is not garbage-collected
        # mid-flight, and discarded on completion.
        self._control_tasks: set[asyncio.Task] = set()
        # GO3 physical button control (Phase 2). Prod-only + meeting-scoped (the
        # reader drains only while run() holds the ch5 session). The action queue
        # + its single worker apply gestures strictly in order; the normalizer +
        # admin client are built lazily on first use. All built lazily on the loop.
        self._gesture_actions: asyncio.Queue | None = None
        self._normalizer = None
        self._server_control = None
        # DOUBLE_CLICK freeze/hold: while set, the write loop skips caption sends
        # so the last frame holds on the lens; a second double-tap resumes.
        self._frozen = False
        # Presentation teleprompter state (Phase 3). Driven off the same reader
        # path as the display mode: the slide/presentation control frames mutate
        # these synchronously and enqueue a re-render, and the write loop reads
        # them at drain time to render either a held 2+2 block (note + live
        # translation) or normal captions. Identity + versions gate every event
        # so a foreign meeting's or an out-of-order frame is dropped:
        #
        #   _meeting_id / _deck_id     the meeting + deck the cursor belongs to
        #   _slide_state_version       monotonic per-meeting slide version floor
        #   _presentation_version      monotonic presentation-mode toggle floor
        #   _presentation_on           whether the 2+2 layout is currently active
        #   _current_slide             the live slide index (None until known)
        #   _current_note              the speaker note for _current_slide, or ""
        #   _notes_cache               per-deck notes (index -> str), None = stale
        #   _notes_generation          bumped per fetch so a raced fetch is dropped
        self._meeting_id: str | None = None
        self._deck_id: str | None = None
        self._slide_state_version = 0
        self._presentation_version = 0
        self._presentation_on = False
        self._current_slide: int | None = None
        self._current_note: str | None = None
        self._notes_cache: list[str] | None = None
        self._notes_generation = 0

    def _apply_pair(self, pair: tuple[str, str]) -> None:
        """Adopt a language pair reported by a view control frame (sync, no I/O).

        Called from the reader path, so it must never await the writer. A pair
        whose two languages match the current one (even reordered, e.g. the admin
        reissuing [en, ja] as [ja, en]) is a no-op: the sides stay put. A pair
        with a different set of languages replaces the slot assignment and asks
        the writer to reissue the ch5 translation_setting so the glasses labels
        track it. The writer serializes that reissue on its own task.
        """
        if self._pair is not None and set(pair) == set(self._pair):
            return
        self._pair = pair
        self.writer.set_language_pair(pair[0], pair[1])

    def _apply_display_mode(self, mode: str) -> None:
        """Adopt a lens display mode reported by a view control frame (sync, no I/O).

        Called from the reader path, so it must never await the writer. A no-op
        when the mode is unchanged. On a change it tells the writer (which flips
        its caption mode + single-column derivation on the next send) and
        re-enqueues the last shown line so the reissue + re-render reach the lens
        even during silence. The queue keeps CANONICAL bilingual lines; the
        writer applies the filter, so re-enqueuing the placed line is enough.
        """
        if mode == self._display_mode:
            return
        self._display_mode = mode
        self.writer.set_display_mode(mode)
        if self._last_line is not None:
            self._enqueue(self._last_line)

    def _apply_brightness(self, level: int) -> None:
        """Adopt a lens brightness level reported by a view control frame.

        Called from the reader path, so it must never await the writer. The
        writer's ``set_brightness`` is async (a real ch5 write, not a queued
        line), so it is scheduled as a tracked background task rather than
        awaited here: the reader keeps running regardless of how long the
        write takes, and the level is never reissued on reconnect (it persists
        on the glasses hardware, unlike the display mode).
        """
        task = asyncio.create_task(self.writer.set_brightness(level))
        self._control_tasks.add(task)
        task.add_done_callback(self._control_tasks.discard)

    def _apply_volume(self, level: int) -> None:
        """Adopt a lens volume level reported by a view control frame.

        See :meth:`_apply_brightness`.
        """
        task = asyncio.create_task(self.writer.set_volume(level))
        self._control_tasks.add(task)
        task.add_done_callback(self._control_tasks.discard)

    def _emit_line(self, line: DisplayLine) -> None:
        """Place the line into fixed language slots, then enqueue it.

        The single emit boundary the reader calls. With no active pair yet the
        line is enqueued unchanged (raw ASR order). With a pair, the line is
        reordered so each language is on its fixed side, and an out-of-pair
        optional target is dropped here rather than swapping the two columns.
        Placement happens at emit time (not at write time) so a mid-meeting pair
        change slots each line by the pair in force when the line arrived.
        """
        if self._pair is not None:
            placed = place_bilingual(line, self._pair)
            if placed is None:
                self.filtered_nonpair += 1
                return
            a, b = self._pair
            line = dataclasses.replace(
                line,
                original=placed[0],
                translation=placed[1],
                source_language=a,
                target_language=b,
            )
        # Track the newest seq handed toward the lens so a later reconnect knows
        # where to resume forwarding. Placement never touches seq, so this holds
        # the true wire order. Legacy lines without a seq leave the floor as-is.
        if line.seq is not None:
            self._last_emitted_seq = line.seq
        # Remember the placed line so a mode change can re-render it in the new
        # mode without waiting for the next utterance.
        self._last_line = line
        # Stamp when a qualified line was handed toward the lens (a filtered
        # out-of-pair line returned above and does not count), so the coordinator
        # can distinguish a quiet meeting from a stalled writer.
        self._last_qualified_ts = time.time()
        self._enqueue(line)

    def _enqueue(self, item: DisplayLine | object) -> None:
        """Enqueue a line or a re-render sentinel, dropping the oldest if full.

        Sync + non-blocking on purpose: the reader (and the sync slide/presentation
        handlers) call this and must never await the writer. Both a real
        DisplayLine and the bare ``_RERENDER`` sentinel share this one drop-oldest
        path so state changes and captions stay strictly ordered.
        """
        try:
            self.queue.put_nowait(item)
            self._note_depth()
            return
        except asyncio.QueueFull:
            pass
        with contextlib.suppress(asyncio.QueueEmpty):
            self.queue.get_nowait()
            # Balance the get so queue.join() accounting stays correct even
            # though this item is dropped rather than written.
            self.queue.task_done()
            self.dropped += 1
        with contextlib.suppress(asyncio.QueueFull):
            self.queue.put_nowait(item)
            self._note_depth()

    def _note_depth(self) -> None:
        depth = self.queue.qsize()
        if depth > self.queue_high_water:
            self.queue_high_water = depth

    def metrics_snapshot(self) -> dict:
        """Aggregated pipeline counters + freshness stamps for the health record.

        Folds the closed ViewClients' counters (accumulated on each reconnect)
        with the currently-connected one, plus the sidecar's own drop/filter
        counters and the writer's send counters. Injected into the coordinator so
        the published health advances with real per-stage state instead of
        collapsing to ``last_delivered_ts: null``.
        """
        vc = self._current_vc
        return {
            "last_qualified_ts": self._last_qualified_ts,
            "last_attempt_ts": self._last_attempt_ts,
            "counters": {
                "emitted": self._agg_emitted + (vc.emitted if vc is not None else 0),
                "forwarded": self._agg_forwarded + (vc.forwarded if vc is not None else 0),
                "filtered_out": self._agg_filtered_out + (vc.filtered_out if vc is not None else 0),
                "deduped": self._agg_deduped + (vc.deduped if vc is not None else 0),
                "filtered_nonpair": self.filtered_nonpair,
                "dropped": self.dropped,
                "queue_high_water": self.queue_high_water,
                "queue_pending": self.queue.qsize(),
                "sends_ok": getattr(self.writer, "sends_ok", 0),
                "sends_dropped": getattr(self.writer, "sends_dropped", 0),
                "sends_timed_out": getattr(self.writer, "sends_timed_out", 0),
                "reconnects": getattr(self.writer, "reconnects", 0),
            },
        }

    def make_view_client(self) -> ViewClient:
        vc = ViewClient(
            emit=self._emit_line,
            catchup_idle_s=self.cfg.catchup_idle_s,
            dedupe_history=self.cfg.dedupe_history,
            on_pair=self._apply_pair,
            on_meta=self._adopt_active_meeting,
            on_meeting_end=self._apply_meeting_end,
            on_display_mode=self._apply_display_mode,
            on_brightness=self._apply_brightness,
            on_volume=self._apply_volume,
            on_meeting_meta=self._apply_meeting_meta,
            on_slide=self._apply_slide_change,
            on_slide_deck=self._apply_slide_deck_changed,
            on_presentation=self._apply_presentation_mode,
            on_notes_ready=self._apply_slide_notes_ready,
            first_connect=not self._connected_once,
            last_emitted_seq=self._last_emitted_seq,
        )
        # Every ViewClient after the first is a reconnect: forward the backlog
        # tail rather than collapse it. Hold the live handle so metrics_snapshot
        # folds its running counters onto the accumulated totals.
        self._connected_once = True
        self._current_vc = vc
        return vc

    async def _write_loop(self) -> None:
        """Serialize ch5: translation/presentation sends first, a due capture when idle.

        A queued item (a caption or a re-render intent) is always drained before a
        capture is initiated (checked first, non-blocking), so lens output keeps
        priority. When nothing is queued, wait until either an item arrives or a
        capture comes due; on the due path the ONLY ch5 work is the tiny screenshot
        (OCR runs elsewhere), so an item arriving mid-capture waits at most that
        bounded budget.

        Presentation mode is a property of the CURRENT sidecar state, not of the
        drained item: ``applied_presentation_mode`` tracks the last transition the
        writer was driven through, and each drain reconciles it with
        ``_presentation_on`` before rendering. Reading current state at drain time
        plus the FIFO/drop-oldest queue means the latest state always wins.
        """
        buttons = _device_touch_enabled() and self.cfg.buttons_enabled
        applied_presentation_mode = False
        while True:
            try:
                item = self.queue.get_nowait()
            except asyncio.QueueEmpty:
                item = None
            if item is None:
                # Idle: a queued item is checked FIRST (above) so it always
                # preempts, then the wait wakes on the sooner of a due capture and
                # the button-poll cadence, so a press during silence is serviced.
                capture_delay = self.coordinator.next_delay()
                if capture_delay is not None and capture_delay <= 0.0:
                    await self.coordinator.grab_frame()
                    await self._poll_gestures(buttons)
                    continue
                try:
                    item = await asyncio.wait_for(
                        self.queue.get(), timeout=self._idle_wait_timeout(capture_delay, buttons)
                    )
                except TimeoutError:
                    # next_delay is max(0, ...), so it reads 0 exactly when the
                    # capture is due: grab only then, else this was a button-poll
                    # wake and no frame is due.
                    due = self.coordinator.next_delay()
                    if due is not None and due <= 0.0:
                        await self.coordinator.grab_frame()
                    await self._poll_gestures(buttons)
                    continue
            try:
                applied_presentation_mode = await self._render_item(
                    item, applied_presentation_mode, buttons
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("translate writer render failed; continuing")
            finally:
                self.queue.task_done()

    async def _render_item(
        self, item: DisplayLine | object, applied_presentation_mode: bool, buttons: bool
    ) -> bool:
        """Render one drained item from CURRENT state; return the applied mode.

        Before rendering, reconcile the writer's presentation layout with
        ``_presentation_on``: on a change, enter or exit presentation (the writer
        owns the committed state machine) and only THEN record the new applied
        mode, so it flips only after the transition landed.

        Presentation ON renders a held 2+2 block from current state (the note for
        the current slide + the display-mode-appropriate translation of the last
        line), so the note shows even before the first transcript line. Presentation
        OFF keeps the existing behavior: a bare re-render sentinel with nothing to
        show is a no-op, a real line is frozen-skipped or sent. Every send /
        transition outcome is recorded through the coordinator's health path.
        """
        presentation_on = self._presentation_on
        if presentation_on != applied_presentation_mode:
            await self._await_keepalive_ready()
            if presentation_on:
                await self.writer.enter_presentation()
            else:
                await self.writer.exit_presentation()
            applied_presentation_mode = presentation_on
        if presentation_on:
            await self._await_keepalive_ready()
            self._last_attempt_ts = time.time()
            outcome = await self.writer.send_presentation_block(
                self._current_note or "", self._presentation_bottom()
            )
            self.coordinator.record_delivery(outcome)
            return applied_presentation_mode
        if item is _RERENDER:
            # A bare re-render with nothing to send (presentation off): no-op. The
            # newest real line already rendered when it was drained.
            return applied_presentation_mode
        if self._frozen:
            # DOUBLE_CLICK hold: skip the send so the last frame stays on the lens
            # (drop the caption). Keep polling gestures here so the unfreeze
            # double-tap is serviced even while continuous speech keeps the queue
            # busy: otherwise the loop never idles to poll and freeze could not be
            # released mid-conversation.
            await self._poll_gestures(buttons)
            return applied_presentation_mode
        await self._await_keepalive_ready()
        self._last_attempt_ts = time.time()
        outcome = await self.writer.send(item)
        # Only lines that actually reached the wire may be scored against a
        # captured frame; a shed or dropped line never showed on the lens.
        self.coordinator.record_delivery(outcome)
        return applied_presentation_mode

    def _idle_wait_timeout(self, capture_delay: float | None, buttons: bool) -> float | None:
        """Pick the idle wake timeout: the sooner of a due capture and a button poll.

        None means block until a caption arrives (no capture scheduled and buttons
        disabled), preserving the pure-send-loop behavior. When buttons are on the
        wait is capped at the gesture poll interval so a press during silence is
        serviced within that cadence; a queued caption still preempts (checked
        before this).
        """
        poll = self.cfg.gesture_poll_interval_s if buttons else None
        candidates = [d for d in (capture_delay, poll) if d is not None]
        return min(candidates) if candidates else None

    async def _poll_gestures(self, buttons: bool) -> None:
        """Drain the GO3 button stream and dispatch, best-effort (never raises).

        Called on the write loop's idle wake and after each idle capture (which
        also drains inbound via ``_process_inbound``), so a press during silence
        lands. A queued caption always preempts (the loop drains the queue first),
        so a caption is never delayed by a poll.
        """
        if not buttons:
            return
        try:
            await self.writer.drain_gestures(self.cfg.gesture_recv_timeout_s)
        except Exception:
            logger.exception("gesture drain failed; continuing")
        await self._dispatch_pending_gestures()

    async def _battery_poll_loop(self) -> None:
        """Periodic glasses + ring battery drain, independent of the write loop.

        Unlike ``_poll_gestures`` (only reached on the write loop's own idle
        wake, gated by ``buttons_enabled``), this runs on its own clock so a
        reading lands even with buttons off or a caption queue that never
        idles. An initial burst of quick drains catches the GLASSES_STATE frame
        the glasses emit within ~1s of connect; afterward it settles to the
        configured steady interval. Only created (see ``run``) when both
        ``battery_enabled`` and the device-touch fence allow it, so this body
        never has to re-check either.
        """
        for _ in range(_BATTERY_BRINGUP_DRAINS):
            await self._battery_tick()
            await asyncio.sleep(_BATTERY_BRINGUP_INTERVAL_S)
        while True:
            await self._battery_tick()
            await asyncio.sleep(self.cfg.battery_poll_interval_s)

    async def _battery_tick(self) -> None:
        """One drain + take + persist cycle, best-effort (never raises).

        ``drain_gestures`` returns immediately when there is no session (it
        never reconnects just to poll), so a tick before the writer has a
        meeting, or between meetings, is quiet rather than an error.
        """
        try:
            await self.writer.drain_gestures(self.cfg.gesture_recv_timeout_s)
            reading = self.writer.take_battery()
        except Exception:
            logger.exception("battery poll failed; continuing")
            return
        if reading is None:
            return
        battery_status.record_battery(
            glasses_pct=reading.glasses_pct, ring_pct=reading.ring_pct, ring_mac=reading.ring_mac
        )

    async def _dispatch_pending_gestures(self) -> None:
        """Normalize pending inbound gestures and enqueue each as a serialized action.

        Guarded so it NEVER raises into the supervised writer task. The normalizer
        (default clock) is built lazily; each emitted gesture is logged and pushed
        onto the single in-order action queue drained by ``_gesture_action_worker``,
        so rapid gestures apply in the order they were pressed.
        """
        try:
            if self._normalizer is None:
                from .go_key import GoKeyNormalizer

                self._normalizer = GoKeyNormalizer()
            pending = self.writer.take_gestures()
            if not pending:
                return
            for gesture in self._normalizer.feed(pending):
                logger.info("go3 gesture: %s", gesture.name)
                self._gesture_action_queue().put_nowait(gesture)
        except Exception:
            logger.exception("gesture dispatch failed; continuing")

    def _gesture_action_queue(self) -> asyncio.Queue:
        """The single serialized gesture-action queue, built lazily on the loop."""
        if self._gesture_actions is None:
            self._gesture_actions = asyncio.Queue()
        return self._gesture_actions

    async def _gesture_action_worker(self) -> None:
        """Drain gesture actions ONE at a time, in order.

        A single long-lived consumer (never concurrent per-gesture tasks) so a
        slow server call cannot let a later gesture overtake an earlier one.
        Best-effort: an action error is caught + logged and the next still runs.
        """
        queue = self._gesture_action_queue()
        while True:
            gesture = await queue.get()
            try:
                await self._run_gesture_action(gesture)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("gesture action failed; continuing")
            finally:
                queue.task_done()

    async def _run_gesture_action(self, gesture) -> None:
        """Apply one normalized gesture (an atomic server action or a local toggle)."""
        from .go_key import GoGesture

        if gesture is GoGesture.DOUBLE_CLICK:
            self._frozen = not self._frozen
            logger.info("lens freeze %s", "on" if self._frozen else "off")
            return
        if gesture is GoGesture.TRIPLE:
            logger.info("presentation toggle: pending Phase 3")
            return
        if gesture in (GoGesture.RING_PREV, GoGesture.RING_NEXT):
            logger.info("ring slide nav: pending Phase 3b")
            return
        client = self._ensure_server_control()
        if gesture is GoGesture.CLICK:
            await client.post_json("/api/admin/audio/glasses/display-mode/cycle", {})
        elif gesture is GoGesture.LONG_PRESS:
            await client.post_json("/api/admin/audio/tts/track/toggle", {"track": "glasses"})
        elif gesture is GoGesture.SWIPE_UP:
            await client.post_json(
                "/api/admin/audio/glasses/brightness/adjust", {"direction": "up"}
            )
        elif gesture is GoGesture.SWIPE_DOWN:
            await client.post_json(
                "/api/admin/audio/glasses/brightness/adjust", {"direction": "down"}
            )
        elif gesture is GoGesture.SWIPE_FWD:
            await client.post_json("/api/admin/audio/glasses/volume/adjust", {"direction": "up"})
        elif gesture is GoGesture.SWIPE_BACK:
            await client.post_json("/api/admin/audio/glasses/volume/adjust", {"direction": "down"})

    def _ensure_server_control(self):
        """Build the loopback admin client lazily (one long-lived cookie session).

        Shared by the GO3 gesture actions (POST) and the presentation notes fetch
        (GET), so one cookie jar covers both.
        """
        if self._server_control is None:
            from .server_control import ServerControlClient

            self._server_control = ServerControlClient(timeout_s=self.cfg.server_control_timeout_s)
        return self._server_control

    async def _await_keepalive_ready(self) -> None:
        """Pause a lens send until the keepalive re-confirms the sink active.

        No-op when no keepalive is attached (dry-run / run_once) or it is already
        ready. Otherwise wait for ``ready``, bounded: a respawn clears it, so this
        PAUSES the writer (the reader's drop-oldest queue absorbs the backpressure)
        rather than racing the re-acquire banner. On the bound the send proceeds
        anyway, since a permanently frozen lens is worse than a possible banner.
        """
        ka = self.keepalive
        if ka is None or ka.ready.is_set():
            return
        try:
            await asyncio.wait_for(ka.ready.wait(), timeout=self.cfg.keepalive_ready_timeout_s)
        except TimeoutError:
            logger.warning(
                "sink keepalive not active after %.1fs; sending anyway (lens may show a banner)",
                self.cfg.keepalive_ready_timeout_s,
            )

    def _build_keepalive(self) -> SinkKeepalive:
        """Construct the real keepalive from the resolved glasses MAC.

        The writer carries the resolved MAC (``InmoTranslateWriter.mac``); fall
        back to the config MAC. The sink node itself is resolved by MAC from
        pw-dump inside the keepalive, so no sink hint is needed here.
        """
        mac = getattr(self.writer, "mac", None) or self.cfg.mac
        return SinkKeepalive(mac=mac)

    async def run_once(self, source: AsyncIterator[str], *, drain: bool = False) -> ViewClient:
        """Run one reader pass over ``source`` with the writer + capture workers.

        Returns the ViewClient (for its counters). Used by the reconnect loop and
        by tests. Does not open/close the writer: lifecycle belongs to the caller
        or to :meth:`run`. With ``drain=True`` the queue is fully written before
        the workers are stopped (do not use with a hung writer).
        """
        writer_task = asyncio.create_task(self._write_loop(), name="bt-writer")
        process_task = asyncio.create_task(self.coordinator.process_loop(), name="lens-process")
        vc = self.make_view_client()
        try:
            await vc.consume(source)
            if drain:
                await self.queue.join()
        finally:
            writer_task.cancel()
            process_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await writer_task
            with contextlib.suppress(asyncio.CancelledError):
                await process_task
        return vc

    def _log_ws_close(self, vc: ViewClient) -> None:
        logger.info(
            "view WS closed (emitted=%d forwarded=%d filtered=%d filtered_nonpair=%d "
            "deduped=%d dropped=%d q_high_water=%d/%d sends_ok=%d sends_dropped=%d); "
            "reconnecting in %.1fs",
            vc.emitted,
            vc.forwarded,
            vc.filtered_out,
            self.filtered_nonpair,
            vc.deduped,
            self.dropped,
            self.queue_high_water,
            self.cfg.queue_maxsize,
            getattr(self.writer, "sends_ok", 0),
            getattr(self.writer, "sends_dropped", 0),
            self.cfg.reconnect_backoff_s,
        )

    def _fold_vc_metrics(self, vc: ViewClient) -> None:
        """Accumulate a closing ViewClient's counters into the long-lived totals.

        The vc is rebuilt on every reconnect and its counters reset, so fold them
        here and drop the live handle, keeping metrics_snapshot monotonic across
        the whole meeting rather than resetting each WS flap.
        """
        self._agg_emitted += vc.emitted
        self._agg_forwarded += vc.forwarded
        self._agg_filtered_out += vc.filtered_out
        self._agg_deduped += vc.deduped
        self._current_vc = None

    def _record_worker_death(self, dead: asyncio.Task) -> None:
        """Record an unexpected worker exit and raise so the process exits nonzero.

        The task is in the completed set and was not cancelled by us, so it either
        raised or returned (a worker loop returning is itself unexpected). Either
        way the lens has no live worker, so the record is written and the process
        fails for systemd to restart.
        """
        exc = dead.exception()
        name = dead.get_name()
        message = f"worker {name} exited unexpectedly" if exc is None else f"worker {name}: {exc!r}"
        self.coordinator.record_worker_error(message)
        raise SidecarWorkerDied(message) from exc

    async def run(self) -> None:
        """Production loop: hold the sink open, open the writer, read+reconnect forever.

        The two worker tasks (BT writer, lens capture) plus a health heartbeat run
        for the whole meeting; the reader is rebuilt each reconnect. The workers
        are SUPERVISED: a reconnect races the reader against them, and an
        unexpected worker exit raises :class:`SidecarWorkerDied` (nonzero exit for
        Restart=on-failure) rather than letting the reader reconnect forever over
        a dead lens. Shutdown cancellation stays clean: the finally block cancels
        the workers and no false death is recorded.
        """
        # Acquire the A2DP transport BEFORE any caption flows, so the one
        # first-acquire banner lands in the pre-caption idle window and is held
        # for the whole meeting. The keepalive is BEST-EFFORT: its start never
        # raises, and any unexpected error here must never take the lens down (a
        # dead lens is worse than an occasional banner), so it is caught.
        if self.keepalive is None and self.cfg.keepalive_enabled:
            self.keepalive = self._build_keepalive()
        if self.keepalive is not None:
            try:
                await self.keepalive.start()
            except Exception:
                logger.exception("sink keepalive start failed; running the lens without it")
        await self.writer.open()
        writer_task = asyncio.create_task(self._write_loop(), name="bt-writer")
        capture_task = asyncio.create_task(self.coordinator.process_loop(), name="lens-process")
        heartbeat_task = asyncio.create_task(
            self.coordinator.heartbeat_loop(self.cfg.heartbeat_interval_s), name="lens-heartbeat"
        )
        # The serialized GO3 gesture-action worker (prod-only + meeting-scoped). It
        # is NOT one of the supervised ``workers`` below: a button action dying
        # must never fail the whole lens (buttons are best-effort), and it only
        # exits on cancel, so it needs no death supervision.
        gesture_task: asyncio.Task | None = None
        if _device_touch_enabled() and self.cfg.buttons_enabled:
            gesture_task = asyncio.create_task(
                self._gesture_action_worker(), name="go3-gesture-actions"
            )
        # Battery telemetry polling (Phase 3c). Independent of buttons_enabled
        # and of the write loop's own idle cadence: it is NOT one of the
        # supervised ``workers`` below, matching gesture_task/heartbeat_task - a
        # battery read hiccup is best-effort observability, never a reason to
        # fail the whole lens.
        battery_task: asyncio.Task | None = None
        if _device_touch_enabled() and self.cfg.battery_enabled:
            battery_task = asyncio.create_task(self._battery_poll_loop(), name="go3-battery-poll")
        workers = (writer_task, capture_task)
        try:
            while True:
                source = self._source_factory()
                vc = self.make_view_client()
                consume_task = asyncio.create_task(vc.consume(source), name="view-consume")
                try:
                    done, _pending = await asyncio.wait(
                        {consume_task, *workers}, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    # A worker death or a shutdown cancellation during the wait
                    # must never leave the reader task running.
                    if not consume_task.done():
                        consume_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await consume_task
                dead = next((w for w in workers if w in done), None)
                if dead is not None:
                    self._record_worker_death(dead)  # raises SidecarWorkerDied
                self._fold_vc_metrics(vc)
                try:
                    consume_task.result()
                    self._log_ws_close(vc)
                except Exception as exc:
                    logger.warning(
                        "view WS error: %s; reconnecting in %.1fs",
                        exc,
                        self.cfg.reconnect_backoff_s,
                    )
                await asyncio.sleep(self.cfg.reconnect_backoff_s)
        finally:
            teardown = [writer_task, capture_task, heartbeat_task]
            if gesture_task is not None:
                teardown.append(gesture_task)
            if battery_task is not None:
                teardown.append(battery_task)
            for task in teardown:
                task.cancel()
            # return_exceptions collects a cancelled worker's CancelledError AND a
            # dead worker's own exception (already recorded), so the cleanup never
            # re-raises over the primary SidecarWorkerDied / CancelledError.
            await asyncio.gather(*teardown, return_exceptions=True)
            if self.keepalive is not None:
                await self.keepalive.stop()
            await self.writer.close()
