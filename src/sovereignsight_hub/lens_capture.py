"""Lens capture + best-effort OCR quality-check, sharing the one ch5 session.

The spike proved there is no separate high-speed transfer channel: a screenshot
arrives inline on the SAME ch5 session the translation writer holds. So this
coordinator does not open a second connection; the display loop steals the
writer's own session for one request/read/ack when a capture is due.

Translation has priority BY SCHEDULING, not by a pre-lock race: the display
write loop always drains a queued line before it grabs a frame, and once the
tiny ch5 screenshot is in flight a newly queued line waits only for it (bounded,
poison+abort on a wedge). The heavy work (OCR + publish) runs OFF the ch5 path in
a background process loop, so it never delays a translation write.

The verdict scores the EXACT last SUCCESSFULLY delivered bilingual pair, snapped
at grab time, so a dropped/backpressured line is never falsely scored and a
lagged frame does not read ``ok``. Health (last delivered send ts + seq, last
error) is tracked SEPARATELY from the last-capture ts: a fresh screenshot is not
proof a translation line was written.

Storage is memory-backed (see ``lens_store``). Capture stops and frames are
removed on any terminal/idle meeting signal via :meth:`clear_meeting`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from pathlib import Path

from . import lens_ocr, lens_store
from .lens_ocr import TextExtractor
from .models import DisplayLine, LensMeetingMeta, SendOutcome
from .translate_writer import GlassesTranslateWriter

logger = logging.getLogger(__name__)


class LensCaptureCoordinator:
    """Own capture scheduling, the delivered pair, OCR verdict, frame store, health."""

    def __init__(
        self,
        writer: GlassesTranslateWriter,
        *,
        runtime_root: str,
        enabled: bool = True,
        interval_s: float = 4.0,
        capture_deadline_s: float = 2.0,
        ring_size: int = 5,
        extractor: TextExtractor | None = None,
        metrics_provider: Callable[[], dict] | None = None,
        state_window_s: float = 15.0,
    ) -> None:
        self._writer = writer
        self._runtime_root = runtime_root
        self._enabled = enabled
        self._interval_s = interval_s
        self._capture_deadline_s = capture_deadline_s
        self._ring_size = ring_size
        self._extractor = extractor
        # Long-lived counter snapshot from the sidecar (emitted/forwarded/dropped/
        # sends, plus the last-qualified/last-attempt stamps). None on the plain
        # coordinator tests; when set, its dict is merged into the health record so
        # a stable meeting surfaces real per-stage state instead of a bare
        # last_delivered age.
        self._metrics_provider = metrics_provider
        # How recent a delivery / qualified event must be to read as flowing /
        # stalled rather than idle (a legitimately quiet meeting).
        self._state_window_s = state_window_s
        self._meta: LensMeetingMeta | None = None
        self._current_dir: Path | None = None
        # The last SUCCESSFULLY delivered line + its seq, snapped at capture time
        # so the verdict scores what the lens was actually asked to show.
        self._last_delivered: SendOutcome | None = None
        # Monotonic clock of the last grab, drives the cadence. Seeded to now so
        # the first capture waits a full interval rather than firing at startup.
        self._last_capture_mono = time.monotonic()
        # Health, published separately from frames.
        self._h_delivered_ts: float | None = None
        self._h_delivered_seq: int | None = None
        self._h_capture_ts: float | None = None
        self._h_heartbeat_ts: float | None = None
        # Per-stage errors, each CLEARED by its own stage's next success so a
        # recovered failure never goes sticky (a shared error would never clear
        # during silence because no delivery happens to clear it). capture_error
        # clears on the next successful capture; send_error on the next delivery;
        # worker_error is written once on a fatal worker exit (the restart clears
        # it since a fresh process starts with none).
        self._h_capture_error: str | None = None
        self._h_capture_error_ts: float | None = None
        self._h_send_error: str | None = None
        self._h_send_error_ts: float | None = None
        self._h_worker_error: str | None = None
        self._h_worker_error_ts: float | None = None
        # Bounded hand-off to the background OCR loop; drop-oldest so a slow OCR
        # never backs up the ch5 loop (the newest frame is the one worth showing).
        self._jobs: asyncio.Queue[tuple[bytes, DisplayLine | None, int | None, str, Path]] = (
            asyncio.Queue(maxsize=4)
        )
        self.captures_ok = 0
        self.captures_empty = 0
        self.captures_dropped = 0

    def set_meeting(self, meta: LensMeetingMeta) -> None:
        """Adopt a meeting (reader path, sync). A new meeting resets + re-points.

        A repeat snapshot / pair-change frame for the same meeting is a no-op. A
        different meeting wipes the old directory (no cross-meeting residue),
        clears the delivered pair, and seeds a fresh health record.
        """
        if self._meta is not None and self._meta.meeting_id == meta.meeting_id:
            return
        if self._current_dir is not None:
            lens_store.wipe_dir(self._current_dir)
        self._meta = meta
        self._current_dir = lens_store.lens_dir(self._runtime_root, meta.meeting_id)
        self._last_delivered = None
        self._h_delivered_ts = None
        self._h_delivered_seq = None
        self._h_capture_ts = None
        self._h_capture_error = None
        self._h_capture_error_ts = None
        self._h_send_error = None
        self._h_send_error_ts = None
        self._h_worker_error = None
        self._h_worker_error_ts = None
        self._write_health()

    def clear_meeting(self) -> None:
        """Stop capturing + remove this meeting's frames (terminal/idle signal).

        Called on meeting_stopped / meeting_cancelled / an idle reconnect
        snapshot, so a running sidecar never keeps capturing or serving an ended
        meeting's frames.
        """
        if self._current_dir is not None:
            lens_store.wipe_dir(self._current_dir)
        self._meta = None
        self._current_dir = None
        self._last_delivered = None

    def record_delivery(self, outcome: SendOutcome) -> None:
        """Record a write outcome (writer-loop path).

        Only a DELIVERED line updates the pair the verdict scores and the
        recent-successful-write health; a dropped line is recorded as an error so
        the card can show a stalled writer, never as something the lens showed.
        """
        if outcome.delivered:
            self._last_delivered = outcome
            self._h_delivered_ts = outcome.ts
            self._h_delivered_seq = outcome.seq
            # A delivery is the send stage's own success: clear any prior drop so
            # a recovered writer does not leave a sticky send error.
            self._h_send_error = None
            self._h_send_error_ts = None
        else:
            self._h_send_error = "translation send dropped"
            self._h_send_error_ts = outcome.ts
        if self._current_dir is not None:
            self._write_health()

    def record_worker_error(self, message: str) -> None:
        """Record an unexpected sidecar worker exit into the health record.

        Called by the sidecar's supervisor (1b) when the writer or capture
        worker dies while the reader keeps reconnecting. Written once on the way
        down: the fatal exit exits the process nonzero and systemd restarts it,
        so a freshly restarted sidecar starts with no worker error.
        """
        self._h_worker_error = message
        self._h_worker_error_ts = time.time()
        self._write_health()

    async def heartbeat_loop(self, interval_s: float) -> None:
        """Advance the health record during silence so a stable meeting stays observable.

        ``record_delivery`` only fires on traffic and captures may be disabled,
        so without this a quiet-but-healthy meeting would surface nothing and
        every failure would still collapse to a null delivery age. Best-effort:
        an unexpected error is logged and the loop continues, so the heartbeat
        can never itself become a failure that takes the lens down.
        """
        while True:
            await asyncio.sleep(interval_s)
            try:
                self._h_heartbeat_ts = time.time()
                self._write_health()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("lens heartbeat write failed; continuing")

    def next_delay(self) -> float | None:
        """Seconds until the next capture is due, or None when capture is off.

        None means the display loop waits only for a queued line (pure send
        loop): capture is disabled, or no meeting is active.
        """
        if not self._enabled or self._meta is None:
            return None
        due_at = self._last_capture_mono + self._interval_s
        return max(0.0, due_at - time.monotonic())

    async def grab_frame(self) -> None:
        """Steal ch5 for one screenshot and hand it to the background OCR loop.

        The ONLY ch5 work here is the screenshot itself (tiny/fast), so a queued
        translation waits at most that bounded budget. OCR + publish happen off
        this path in :meth:`process_loop`.
        """
        self._last_capture_mono = time.monotonic()
        meta = self._meta
        directory = self._current_dir
        if meta is None or directory is None:
            return
        try:
            image = await self._writer.capture_screenshot(self._capture_deadline_s)
        except Exception as exc:
            self._h_capture_error = f"capture failed: {exc}"
            self._h_capture_error_ts = time.time()
            self._write_health()
            return
        if image is None:
            self.captures_empty += 1
            return
        self._h_capture_ts = time.time()
        # A frame arrived: the capture stage's own success clears any prior
        # capture error, even mid-silence (no delivery is needed to clear it).
        self._h_capture_error = None
        self._h_capture_error_ts = None
        self._write_health()
        delivered = self._last_delivered
        line = delivered.line if delivered is not None else None
        seq = delivered.seq if delivered is not None else None
        # While a presentation block is held, the lens shows a speaker note (top)
        # plus the live translation, NOT the last transcript pair, so scoring the
        # frame against that pair would read as a spurious mismatch. Suppress by
        # not handing a reference line: evaluate then returns ``unavailable``
        # (ambiguous), never ``mismatch``. Gating on the writer's own presentation
        # flag keeps lens_capture from having to know the block's text.
        if getattr(self._writer, "presentation_active", False):
            line = None
            seq = None
        job = (image, line, seq, meta.meeting_id, directory)
        try:
            self._jobs.put_nowait(job)
        except asyncio.QueueFull:
            # Drop the oldest pending frame for the newest: the preview is
            # current-only, so a stale queued frame is worthless.
            with contextlib.suppress(asyncio.QueueEmpty):
                self._jobs.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                self._jobs.put_nowait(job)

    async def process_loop(self) -> None:
        """Background OCR + publish; never touches ch5, so it cannot delay sends."""
        while True:
            image, line, seq, meeting_id, directory = await self._jobs.get()
            try:
                # Drop a frame whose meeting is no longer current (a transition
                # during OCR): it must never be published under the new meeting.
                if self._meta is None or self._meta.meeting_id != meeting_id:
                    self.captures_dropped += 1
                    continue
                verdict = await asyncio.to_thread(
                    lens_ocr.evaluate, image, line, delivered_seq=seq, extractor=self._extractor
                )
                if self._meta is None or self._meta.meeting_id != meeting_id:
                    self.captures_dropped += 1
                    continue
                published = await asyncio.to_thread(
                    lens_store.publish_frame,
                    directory,
                    meeting_id=meeting_id,
                    image=image,
                    verdict=verdict,
                    ring_size=self._ring_size,
                )
                if published is None:
                    self.captures_empty += 1
                else:
                    self.captures_ok += 1
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("lens capture processing failed; continuing")

    def _active_error(self) -> tuple[str | None, float | None]:
        """The single most relevant active per-stage error, for the aggregate.

        Kept so the existing ``last_error`` key (read by the glasses card JS)
        stays honest: a fatal worker exit outranks a capture failure, which
        outranks a dropped send. None when no stage currently has an error.
        """
        if self._h_worker_error is not None:
            return self._h_worker_error, self._h_worker_error_ts
        if self._h_capture_error is not None:
            return self._h_capture_error, self._h_capture_error_ts
        if self._h_send_error is not None:
            return self._h_send_error, self._h_send_error_ts
        return None, None

    def _derive_state(self, last_qualified_ts: float | None, queue_pending: int) -> str:
        """Classify the lens as idle / flowing / stalled / error.

        Any active per-stage error wins (``error``). Otherwise a recent delivery
        is ``flowing``; recent qualified content or a pending queue with no
        recent delivery is ``stalled`` (the writer is behind); neither recent is
        ``idle`` (a legitimately quiet meeting, NOT a stall). A recovered
        capture during silence therefore returns to idle/flowing with no sticky
        error, which is the whole point of the per-stage split.
        """
        active_error, _ = self._active_error()
        if active_error is not None:
            return "error"
        now = time.time()
        if (
            self._h_delivered_ts is not None
            and (now - self._h_delivered_ts) <= self._state_window_s
        ):
            return "flowing"
        qualified_recent = (
            last_qualified_ts is not None and (now - last_qualified_ts) <= self._state_window_s
        )
        if qualified_recent or queue_pending > 0:
            return "stalled"
        return "idle"

    def _health(self) -> dict:
        metrics = self._metrics_provider() if self._metrics_provider is not None else {}
        counters = metrics.get("counters", {})
        last_qualified_ts = metrics.get("last_qualified_ts")
        queue_pending = counters.get("queue_pending", 0)
        active_error, active_error_ts = self._active_error()
        return {
            "meeting_id": self._meta.meeting_id if self._meta is not None else None,
            "last_delivered_ts": self._h_delivered_ts,
            "last_delivered_seq": self._h_delivered_seq,
            "last_capture_ts": self._h_capture_ts,
            "last_qualified_ts": last_qualified_ts,
            "last_attempt_ts": metrics.get("last_attempt_ts"),
            "heartbeat_ts": self._h_heartbeat_ts,
            "capture_error": self._h_capture_error,
            "capture_error_ts": self._h_capture_error_ts,
            "send_error": self._h_send_error,
            "send_error_ts": self._h_send_error_ts,
            "worker_error": self._h_worker_error,
            "worker_error_ts": self._h_worker_error_ts,
            # Aggregate of the per-stage errors, kept so the glasses card's
            # existing last_error read stays truthful; additive, never removed.
            "last_error": active_error,
            "last_error_ts": active_error_ts,
            "state": self._derive_state(last_qualified_ts, queue_pending),
            "counters": counters,
        }

    def _write_health(self) -> None:
        if self._current_dir is None:
            return
        try:
            lens_store.write_health(self._current_dir, self._health())
        except OSError as exc:
            logger.warning("lens health write failed: %s", exc)
