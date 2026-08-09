"""The serialized Bluetooth writer that pushes bilingual lines to the lens.

The display sidecar drains a bounded queue and calls ``send`` here. Sends are
serialized (one ch5 write in flight) and each is time-bounded so a wedged BT
write cannot pin the writer task forever. Crucially, this writer never touches
the WS reader: backpressure lives in the queue (drop-oldest), so even a writer
that blocks forever cannot stall the reader.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import os
import threading
from typing import TYPE_CHECKING, Protocol

from .lens_text import bound_lens_text
from .models import DisplayLine, SendOutcome
from .translate_writer_presentation import PresentationWriterMixin

if TYPE_CHECKING:
    from .battery import BatteryReading
    from .go_key import Observation

logger = logging.getLogger(__name__)

# The GO3 binds to a stable non-empty numeric account (an empty account is
# refused with errorCode 4 and the glasses never leave "Please connect to
# phone"). This is meeting-scribe's owner id for the glasses: a placeholder is
# fine, it only has to be stable and distinct from a phone's account.
DEFAULT_BIND_ACCOUNT = "700000426"


def _clamp(level: int) -> int:
    """Clamp a raw brightness/volume level to the 0-100 wire range.

    The driver's ``control_brightness``/``control_volume`` builders do not
    clamp (the caller is trusted), so this is the writer's own safety net: a
    caller that somehow passes an out-of-range value can never push it onto
    ch5. The server-side setter validates strictly and rejects an out-of-range
    request with a 400 before it ever reaches here; this is a second, cheap
    line of defense at the wire boundary.
    """
    return min(max(int(level), 0), 100)


class GlassesTranslateWriter(Protocol):
    """Push bilingual lines to the glasses over ch5."""

    async def open(self) -> None: ...

    async def send(self, line: DisplayLine) -> SendOutcome:
        """Push one line; report whether it reached the wire (+ its seq/ts).

        The return is the delivery truth the lens quality-check needs: a line
        can be shed by backpressure or dropped after a wedge, so only a
        ``delivered`` outcome may be scored against a captured frame.
        """
        ...

    def set_language_pair(self, source_language: str, target_language: str) -> None:
        """Re-pin the ch5 translation setting to ``(source, target)``.

        Sync and non-blocking: the reader calls this when the meeting's language
        pair changes and must never await Bluetooth. Any actual ch5 write is
        deferred to the writer's own serialized send path.
        """
        ...

    def set_display_mode(self, mode: str) -> None:
        """Re-pin the lens display filter (``both``/``en``/``ja``).

        Sync and non-blocking, like :meth:`set_language_pair`: the reader calls
        this on a mode change and must never await Bluetooth. The next serialized
        send derives both the caption mode and the single-column content from the
        new value.
        """
        ...

    async def capture_screenshot(self, deadline_s: float = 2.0) -> bytes | None:
        """Steal the ch5 session to request + read one inline lens screenshot.

        Serialized under the SAME lock as ``send`` so it never overlaps a
        translation write. None when there is no session, the capture times out,
        or no image arrives. The display loop only calls this when no line is
        queued, so translation keeps priority.
        """
        ...

    async def set_brightness(self, level: int) -> bool:
        """Push a standalone ch5 brightness command (0-100). True on success.

        Serialized under the SAME lock as ``send``/``capture_screenshot``, like
        a one-shot steal of the session rather than a queued line. Never
        reissued on reconnect: the level persists on the glasses hardware, so a
        fresh session already carries whatever was last set.
        """
        ...

    async def set_volume(self, level: int) -> bool:
        """Push a standalone ch5 volume command (0-100). See :meth:`set_brightness`."""
        ...

    async def drain_gestures(self, timeout_s: float = 0.05) -> None:
        """Non-blocking poll of the inbound ch5 stream for GO3 button frames.

        Serialized under the SAME lock as ``send`` (a concurrent RECV while a
        SEND is in flight corrupts the shared worker pipe). Returns at once when
        there is no session, so button polling never forces a ch5 connection.
        """
        ...

    def take_gestures(self) -> list[Observation]:
        """Return + clear the raw gesture observations decoded since the last call."""
        ...

    def take_battery(self) -> BatteryReading | None:
        """Return + clear the staged glasses/ring battery reading, if any decoded
        since the last call. Decoded on the same inbound path as gestures
        (``drain_gestures`` / ``_process_inbound``); this only reads the slot."""
        ...

    @property
    def presentation_active(self) -> bool:
        """True while a held presentation block is on the lens (revised in place)."""
        ...

    async def enter_presentation(self) -> None:
        """Switch the lens into the 2+2 presentation layout and hold one block.

        Reissues the both-mode ``ALL_DISPLAY`` setting and keeps it across a
        mid-presentation reconnect. Idempotent while already active.
        """
        ...

    async def send_presentation_block(self, note: str, translation: str) -> SendOutcome:
        """Revise the held block to ``(note, translation)``, bounded to the lens slot.

        Sends an ``is_finished=False`` both-mode block that REPLACES the prior one
        in place (no restack), so unlike ``send`` it never dedupes a repeat. The
        outcome carries the bounded text actually shown and a stable synthetic seq.
        """
        ...

    async def exit_presentation(self) -> None:
        """Leave presentation mode; finalize the block and restore normal captions.

        Best-effort and non-raising (called on shutdown / meeting-stop): it
        finalizes the in-progress block, restores the prior display mode, re-arms
        the caption setting, and clears the flag regardless of any write failure.
        """
        ...

    async def close(self) -> None: ...


class InmoTranslateWriter(PresentationWriterMixin):
    """Real writer: hold one ch5 session and push TranslationTextContent.

    HARDWARE PATH. All Bluetooth is lazy-imported from the inmo driver. A single
    asyncio lock serializes sends. Each blocking RFCOMM write runs on a DEDICATED
    single-thread executor under a timeout, so a wedged write is bounded and,
    crucially, cannot overlap the next one.

    A write that exceeds ``write_timeout_s`` is treated as a POISONED connection,
    not a recoverable hiccup: ``asyncio.wait_for`` only cancels the await, the
    executor thread stays blocked in the kernel send forever, so the session (and
    its thread) can never be reused (a second write would queue behind the stuck
    one, corrupting ch5 order). The poisoned session is aborted at the driver
    level (see ``Session.abort``), its thread abandoned, and a FRESH session is
    reconnected before the line is retried exactly once. If the fresh session also
    wedges, the line is dropped and counted.
    """

    def __init__(
        self,
        *,
        mac: str,
        role: str = "phone",
        source_language: str = "en",
        target_language: str = "ja",
        pickup: str = "omni",
        mode: str = "simultaneous",
        online: bool = True,
        write_timeout_s: float = 3.0,
        connect_timeout_s: float = 40.0,
        open_attempts: int = 3,
        open_retry_delay_s: float = 1.5,
        configure_display: bool = True,
        bind_account: str = DEFAULT_BIND_ACCOUNT,
    ) -> None:
        self.mac = mac
        self.bind_account = bind_account
        self.role = role
        self.source_language = source_language
        self.target_language = target_language
        self.pickup = pickup
        self.mode = mode
        self.online = online
        self.write_timeout_s = write_timeout_s
        # Lens display filter (display-only): "both" columns, or a single
        # language. The reader flips it via set_display_mode; each send derives
        # its caption mode + content from a single snapshot of this value.
        self._display_mode = "both"
        # Bound on a reconnect bring-up (ensure_bond + ch5 connect + config).
        # Generous: bluetoothctl connect alone can take ~25s. A reconnect that
        # blows past this is abandoned like a wedged write and the line dropped.
        self.connect_timeout_s = connect_timeout_s
        self.open_attempts = open_attempts
        self.open_retry_delay_s = open_retry_delay_s
        self.configure_display = configure_display
        self._session = None
        # Dedicated single-thread executor for ch5 writes on ``_session``. One
        # thread means a wedged write cannot overlap the next; on a poison it is
        # shut down without waiting (the stuck thread is abandoned) and replaced.
        self._executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._lock = asyncio.Lock()
        self.sends_ok = 0
        self.sends_timed_out = 0
        # Successful reconnect-and-retry recoveries, and lines dropped after a
        # reconnect+retry still wedged (or a reconnect that failed outright).
        self.reconnects = 0
        self.sends_dropped = 0
        # Set when the language pair changed and the ch5 translation_setting has
        # not yet been reissued. Checked under the send lock so the reissue rides
        # the serialized writer path, not the reader that flipped the pair.
        self._setting_dirty = False
        # The last (original, translation) columns actually written to the lens.
        # A segment's later revisions refine only the translation, so in a
        # single-language filter the shown column is byte-identical across
        # revisions and would restack the same caption on the lens (the "seeing
        # duplication on the glasses" report). Suppressing an identical repeat
        # here dedupes at the point the display mode is applied, which the reader
        # cannot do (it dedupes the canonical bilingual line, not the filtered
        # column). Cleared on a reconnect: a fresh session starts with a blank
        # lens, so the next line must be written even if its text is unchanged.
        self._last_sent_columns: tuple[str, str] | None = None
        # Lines suppressed as an exact repeat of what is already on the lens.
        self.sends_deduped = 0
        # Whether a caption is currently shown in the ACTIVE display mode. The
        # single-language newline prefix is applied only when this is set, so the
        # first caption after a mode change (which clears the lens) or a reconnect
        # starts clean with no leading blank line. Reset on both events.
        self._lens_has_line = False
        # Inbound GO3 button state (Phase 2). recv_frames on the shared executor
        # decodes button carriers into raw observations. The pending list needs a
        # threading lock, not the asyncio send lock: _process_inbound also runs on
        # the writer thread (from _blocking_capture), off the asyncio loop.
        # SCRIBE_GOKEY_BRINGUP logs each inbound carrier so a real press reveals
        # which carriers actually fire (the temple carrier on our ch5 is unproven).
        self._gestures: list[Observation] = []
        self._gestures_lock = threading.Lock()
        self._gokey_bringup = os.environ.get("SCRIBE_GOKEY_BRINGUP") == "1"
        # Inbound GO3 battery telemetry (glasses + ring), staged the same way as
        # _gestures/_gestures_lock and by the same _process_inbound call: only
        # the latest decoded reading is kept (battery is a level, not a discrete
        # event stream), so a fresh decode replaces rather than accumulates.
        self._battery: BatteryReading | None = None
        self._battery_lock = threading.Lock()
        # Presentation mode (see PresentationWriterMixin). The writer-side source
        # of truth a reconnect and the capture path key off: while active, the
        # lens holds ONE in-progress translation_text block revised in place.
        self._presentation_active = False
        # Monotonic identity for presentation blocks: they carry no upstream wire
        # seq, so the SendOutcome uses this counter as a stable sequence instead.
        self._presentation_seq = 0

    def _mode_enum(self):
        from inmo_go3.core import enums

        return (
            enums.TranslationModeType.DIALOGUE
            if self.mode == "dialogue"
            else enums.TranslationModeType.SIMULTANEOUS
        )

    def _captions_for_mode(self, mode: str):
        """Map a display mode to the ch5 caption field.

        ``both`` shows both columns (ALL_DISPLAY); a single language renders one
        column (ONLY_TRANSLATION), which is exactly the caption the single-column
        content below is built for.
        """
        from inmo_go3.core import enums

        return (
            enums.GlassesCaptions.ALL_DISPLAY
            if mode == "both"
            else enums.GlassesCaptions.ONLY_TRANSLATION
        )

    def _text_for_mode(self, line: DisplayLine, mode: str) -> tuple[str, str]:
        """Return the ``(original, translation)`` text columns for ``mode``.

        ``both`` passes the canonical bilingual pair through unchanged. A single
        language puts the chosen language's text in the translation column (what
        ONLY_TRANSLATION renders) and blanks the original, using the active pair
        to know which of ``original``/``translation`` holds the chosen language.
        If the chosen language is not in the active pair (shouldn't happen once
        the setter validates against the meeting pair), the original text is used
        so the lens still shows something rather than blanking.
        """
        if mode == "both":
            return line.original, line.translation
        if self.source_language == mode:
            chosen = line.original
        elif self.target_language == mode:
            chosen = line.translation
        else:
            chosen = line.original
        return "", chosen

    def _translation_setting_payload(self, captions=None) -> bytes:
        """Build the ch5 TranslationSetting for the current source/target pair.

        Pure (no BT). Reused by open() and by the mid-meeting reissue so the pair
        the glasses labels show always tracks the pair the sidecar places to.
        ``captions`` defaults to the caption mode for the current display filter;
        the send path passes an explicit value so the reissue rides the SAME mode
        snapshot as the line content.
        """
        from .messages_ext import translation_setting_with_pickup

        if captions is None:
            captions = self._captions_for_mode(self._display_mode)
        return translation_setting_with_pickup(
            self.source_language,
            self.target_language,
            pickup=self.pickup,
            mode=self._mode_enum(),
            captions=captions,
            online=self.online,
        )

    @staticmethod
    def _new_executor() -> concurrent.futures.ThreadPoolExecutor:
        return concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="ch5-writer")

    def _bring_up_session(self):
        """Establish a bound ch5 session, then push the initial config.

        transport.establish runs the app-level BIND handshake (ensure_bond + ch5
        connect + BleConnectBind{BIND_USERDATA} + query + classify). Without the
        bind the GO3 stays on its "Please connect to phone" home screen and every
        translation line is silently ignored, which is the "connected but blank
        lens" failure. Runs on the writer thread.
        """
        from inmo_go3.core import messages, transport

        session = transport.establish(self.mac, self.bind_account)
        if self.configure_display:
            session.send_payload(messages.switch_translation_open(self._mode_enum()))
            # A session built mid-presentation must come up in the both-mode
            # ALL_DISPLAY layout so the held 2+2 block keeps rendering after a
            # reconnect; otherwise it follows the current caption filter. Issued
            # once here so the reconnect paths never double-issue the setting.
            setting = (
                self._presentation_setting_payload()
                if self._presentation_active
                else self._translation_setting_payload()
            )
            session.send_payload(setting)
        return session

    async def open(self) -> None:
        # Bring the ch5 session up, retrying a transient bring-up failure a few
        # times before failing loud. transport.establish already retries the bind
        # handshake; this outer loop covers a transient ch5 connect blip (the
        # glasses momentarily unreachable) so a single hiccup at meeting-start does
        # not crash the sidecar. Only a PERSISTENT failure propagates, so the unit
        # restart + the meeting watchdog remain the last-resort recovery, not the
        # first response to a flaky read. The dedicated executor is created here
        # and reused for every write until a poison replaces it.
        self._executor = self._new_executor()
        self._last_sent_columns = None
        self._lens_has_line = False
        loop = asyncio.get_running_loop()
        last_exc: Exception | None = None
        for attempt in range(self.open_attempts):
            try:
                self._session = await loop.run_in_executor(self._executor, self._bring_up_session)
                logger.info("inmo translate writer open: mac=%s role=%s", self.mac, self.role)
                return
            except Exception as exc:  # broad by intent: retry any bring-up failure, then surface it
                last_exc = exc
                logger.warning(
                    "translate writer bring-up attempt %d/%d failed: %s",
                    attempt + 1,
                    self.open_attempts,
                    exc,
                )
                if attempt + 1 < self.open_attempts:
                    await asyncio.sleep(self.open_retry_delay_s)
        raise last_exc if last_exc is not None else RuntimeError("translate writer bring-up failed")

    def set_language_pair(self, source_language: str, target_language: str) -> None:
        if (source_language, target_language) == (self.source_language, self.target_language):
            return
        self.source_language = source_language
        self.target_language = target_language
        # Reissue on the next send so the glasses labels follow the new pair. The
        # sidecar has already re-pinned its own placement, so lines are ordered
        # correctly even before this ch5 reissue lands.
        self._setting_dirty = True

    def set_display_mode(self, mode: str) -> None:
        if mode == self._display_mode:
            return
        self._display_mode = mode
        # A mode change reissues the caption setting, which clears the lens, so the
        # first caption in the new mode starts a fresh line (no leading newline).
        self._lens_has_line = False
        # Reissue the translation_setting (with the new caption mode) on the next
        # send, mirroring set_language_pair. The sidecar re-enqueues the last line
        # so the reissue + re-render land even during silence.
        self._setting_dirty = True

    async def _write_once(self, payload: bytes) -> bool:
        """One serialized, time-bounded ch5 write on the current session.

        True on success. On timeout the connection is POISONED (aborted + its
        writer thread abandoned) and False is returned with ``_session`` cleared:
        the caller must reconnect before any further write, never reuse the stuck
        session. Returns False (without poisoning) when there is no session, so a
        caller that has not reconnected yet falls through to its reconnect path.
        """
        session = self._session
        if session is None:
            return False
        # A session set without going through open() (e.g. a caller that injected
        # one directly) has no dedicated writer thread yet; create it lazily so the
        # session/executor invariant holds. open() and the reconnect path normally
        # create it; the poison path clears both together, never leaving this state.
        if self._executor is None:
            self._executor = self._new_executor()
        executor = self._executor
        loop = asyncio.get_running_loop()
        try:
            await asyncio.wait_for(
                loop.run_in_executor(executor, session.send_payload, payload),
                timeout=self.write_timeout_s,
            )
            return True
        except TimeoutError:
            self.sends_timed_out += 1
            logger.warning(
                "translate ch5 write wedged after %.1fs; poisoning connection", self.write_timeout_s
            )
            self._poison(session, executor)
            return False

    def _poison(self, session, executor: concurrent.futures.ThreadPoolExecutor) -> None:
        """Abandon a wedged session and its writer thread. Neither is reused.

        The write thread is blocked in a kernel send that ``wait_for`` cannot
        cancel, so: clear the handles first (no other write can pick them up),
        abort the session at the driver level (closing the socket / killing the
        worker subprocess unblocks the stuck send so its thread can die), then
        shut the executor down WITHOUT waiting for that thread to finish.
        """
        self._session = None
        self._executor = None
        with contextlib.suppress(Exception):
            session.abort()
        executor.shutdown(wait=False, cancel_futures=True)

    async def _reconnect(self) -> bool:
        """Build a FRESH session + writer thread. True on success.

        Never touches the poisoned session/executor (already abandoned by
        ``_poison``). A reconnect that itself wedges or errors is bounded by
        ``connect_timeout_s`` and leaves the writer session-less; the caller
        drops the line and a later send retries the reconnect.
        """
        executor = self._new_executor()
        loop = asyncio.get_running_loop()
        try:
            session = await asyncio.wait_for(
                loop.run_in_executor(executor, self._bring_up_session),
                timeout=self.connect_timeout_s,
            )
        except Exception as exc:
            logger.warning("ch5 reconnect failed: %s", exc)
            executor.shutdown(wait=False, cancel_futures=True)
            self._session = None
            self._executor = None
            return False
        self._session = session
        self._executor = executor
        # Fresh session = blank lens: the next line must write even if its text
        # matches the last one sent on the dead session, and starts a fresh line.
        self._last_sent_columns = None
        self._lens_has_line = False
        return True

    @staticmethod
    def _outcome(line: DisplayLine, delivered: bool) -> SendOutcome:
        import time

        return SendOutcome(line=line, delivered=delivered, ts=time.time(), seq=line.seq)

    async def send(self, line: DisplayLine) -> SendOutcome:
        from inmo_go3.core import enums, messages

        role = (
            enums.TranslationRole.GLASSES if self.role == "glasses" else enums.TranslationRole.PHONE
        )
        # ONE snapshot of the display mode drives BOTH the caption field reissued
        # to the glasses AND the text columns, taken before any await so a mode
        # switch mid-drain can never render single-language content under the
        # both-columns caption (or vice versa). The flip only affects the NEXT
        # send (via the dirty flag + the sidecar's last-line re-enqueue).
        mode = self._display_mode
        captions = self._captions_for_mode(mode)
        original_col, translation_col = self._text_for_mode(line, mode)
        columns = (original_col, translation_col)
        # The GO3 lens caption area holds ~4 lines and auto-scrolls to the newest
        # (measured on-device). In a single-language filter the lens APPENDS each
        # caption onto one running line, so distinct utterances run together and
        # are hard to follow. Prefix a newline (verified on-device to render as a
        # line break) once a line is already showing, so the transcript grows
        # vertically into that 4-line rolling window instead. Display-only: the
        # dedup below compares the RAW columns, so an exact repeat is still
        # suppressed and never spends a line.
        display_translation = translation_col
        if mode != "both" and translation_col and self._lens_has_line:
            display_translation = "\n" + translation_col
        payload = messages.translation_text(
            original_col,
            display_translation,
            role=role,
            is_finished=True,
        )
        async with self._lock:
            # A prior send may have poisoned the session; rebuild before writing.
            if self._session is None and not await self._reconnect():
                self.sends_dropped += 1
                logger.warning("ch5 session down and reconnect failed; dropping line")
                return self._outcome(line, False)
            # Suppress an exact repeat of what is already on the lens. A segment's
            # later revisions refine only the hidden column, so the shown text is
            # byte-identical and would restack the same caption. A pending setting
            # reissue (mode/pair change) still forces the write.
            if not self._setting_dirty and columns == self._last_sent_columns:
                self.sends_deduped += 1
                return self._outcome(line, True)
            # Reissue the pair + caption setting ahead of the line so the labels
            # and caption mode track this snapshot. Clear dirty BEFORE the await
            # so a mode/pair flip that lands mid-write re-arms the reissue for the
            # NEXT send instead of being clobbered by the post-await clear. A
            # wedge here poisons the session; the payload path below reconnects a
            # fresh session already reconfigured with the current pair + caption.
            if self._setting_dirty and self.configure_display:
                self._setting_dirty = False
                await self._write_once(self._translation_setting_payload(captions))
            # Deliver the line. A wedge poisons the session; reconnect a fresh one
            # and retry exactly once.
            if await self._write_once(payload):
                self.sends_ok += 1
                self._last_sent_columns = columns
                self._lens_has_line = True
                return self._outcome(line, True)
            if not await self._reconnect():
                self.sends_dropped += 1
                logger.warning("ch5 reconnect failed after wedge; dropping line")
                return self._outcome(line, False)
            # The fresh session was brought up with the current pair.
            self._setting_dirty = False
            if await self._write_once(payload):
                self.sends_ok += 1
                self.reconnects += 1
                self._last_sent_columns = columns
                self._lens_has_line = True
                return self._outcome(line, True)
            self.sends_dropped += 1
            logger.warning("ch5 write wedged again on fresh session; dropping line after one retry")
            return self._outcome(line, False)

    def _blocking_capture(self, session, deadline_s: float) -> bytes | None:
        """Request one screenshot and read the inline image on the writer thread.

        Runs on the dedicated ch5 executor so it cannot overlap a translation
        write. The image arrives inline on ch5 (the spike proved a tiny 640x480
        PNG, no separate transfer channel), so a fresh reassembler drains the
        frames until one image completes or the deadline passes, then acks it as
        the app does after ``pushImage``. Ack only on success, mirroring the
        console flow.
        """
        import time

        from . import camera_control
        from .image_transfer import ImageAssembler, MediaFrameReassembler, iter_completed_images

        session.send_payload(camera_control.screenshot_request())
        reassembler = MediaFrameReassembler()
        assembler = ImageAssembler()
        deadline = time.monotonic() + deadline_s
        image = None
        while time.monotonic() < deadline:
            frames = session.recv_frames(min(0.5, deadline_s))
            # A button frame can land inside a screenshot batch; classify it here
            # (writer thread) so it is not discarded with the non-image frames.
            self._process_inbound(frames)
            for img in iter_completed_images(frames, reassembler=reassembler, assembler=assembler):
                image = img
                break
            if image is not None:
                break
        if image is None:
            return None
        session.send_payload(camera_control.screenshot_ack())
        return image.data

    async def capture_screenshot(self, deadline_s: float = 2.0) -> bytes | None:
        async with self._lock:
            if self._session is None and not await self._reconnect():
                return None
            if self._executor is None:
                self._executor = self._new_executor()
            session = self._session
            executor = self._executor
            loop = asyncio.get_running_loop()
            try:
                return await asyncio.wait_for(
                    loop.run_in_executor(executor, self._blocking_capture, session, deadline_s),
                    # The recv loop is self-bounded by deadline_s; the extra
                    # budget covers a request/ack send that could itself wedge.
                    timeout=deadline_s + 2 * self.write_timeout_s,
                )
            except TimeoutError:
                self.sends_timed_out += 1
                logger.warning("ch5 screenshot capture wedged; poisoning connection")
                self._poison(session, executor)
                return None

    async def drain_gestures(self, timeout_s: float = 0.05) -> None:
        async with self._lock:
            session = self._session
            if session is None:
                # Never reconnect just to poll: button polling stays meeting
                # scoped and must not force a ch5 connection.
                return
            if self._executor is None:
                self._executor = self._new_executor()
            executor = self._executor
            loop = asyncio.get_running_loop()
            try:
                frames = await asyncio.wait_for(
                    loop.run_in_executor(executor, session.recv_frames, timeout_s),
                    # recv_frames self-bounds by timeout_s; the extra budget covers
                    # a read that wedges and never returns, poisoned like a stuck
                    # write (the thread stays blocked, so the session is abandoned).
                    timeout=timeout_s + self.write_timeout_s,
                )
            except TimeoutError:
                self.sends_timed_out += 1
                logger.warning(
                    "ch5 gesture recv wedged after %.2fs; poisoning connection", timeout_s
                )
                self._poison(session, executor)
                return
            self._process_inbound(frames)

    def _process_inbound(self, frames) -> None:
        """Classify inbound ch5 frames into pending gestures + battery telemetry.
        PURE + thread-safe.

        Runs both on the asyncio drain path and on the writer thread (called from
        ``_blocking_capture`` so a button or battery frame riding a screenshot
        batch is classified, not discarded). Guarded by its own threading locks
        and never raises: a decode error on one batch must not kill a capture or
        the drain.
        """
        if not frames:
            return
        try:
            from .battery import decode_battery
            from .go_key import classify_go_key

            observations = classify_go_key(frames)
            reading = decode_battery(frames)
            if self._gokey_bringup:
                self._log_bringup_frames(frames)
        except Exception:
            logger.exception("gesture inbound processing failed; dropping this batch")
            return
        if observations:
            with self._gestures_lock:
                self._gestures.extend(observations)
        if reading is not None:
            with self._battery_lock:
                self._battery = reading

    def take_gestures(self) -> list[Observation]:
        with self._gestures_lock:
            pending = self._gestures
            self._gestures = []
        return pending

    def take_battery(self) -> BatteryReading | None:
        with self._battery_lock:
            pending = self._battery
            self._battery = None
        return pending

    def _log_bringup_frames(self, frames) -> None:
        """Log each inbound single-fragment CRC-ok frame's msg_type + payload length.

        Bring-up only (``SCRIBE_GOKEY_BRINGUP=1``): the temple ``touch`` carrier
        on our ch5 is unconfirmed, so a real press logs which carriers fire and we
        bind what we actually see.
        """
        from inmo_go3.core.enums import EnvelopeField
        from inmo_go3.core.protobuf import parse_fields

        for frame in frames:
            payload = getattr(frame, "payload", None)
            if getattr(frame, "total_packets", None) != 1 or payload is None:
                continue
            if not getattr(frame, "crc_ok", False):
                continue
            msg_type = None
            for f, _wire, value in parse_fields(payload):
                if f == int(EnvelopeField.MSG_TYPE):
                    msg_type = value
                    break
            logger.info(
                "gokey bringup: inbound frame msg_type=%s payload_len=%d", msg_type, len(payload)
            )

    async def send_control_setting(self, payload: bytes) -> bool:
        """Push one standalone control-command payload (brightness/volume).

        Serialized under the SAME lock as ``send``/``capture_screenshot`` so it
        never overlaps another ch5 write. Mirrors ``capture_screenshot``'s
        lock+reconnect+poison shape rather than ``send``'s dirty-flag reissue
        model: there is no lens content or caption mode to snapshot here, just
        one command to deliver. A wedge poisons the connection (inside
        ``_write_once``); one reconnect+retry on a fresh session, then give up.
        """
        async with self._lock:
            if self._session is None and not await self._reconnect():
                return False
            if await self._write_once(payload):
                return True
            if not await self._reconnect():
                return False
            return await self._write_once(payload)

    async def set_brightness(self, level: int) -> bool:
        from inmo_go3.core import messages

        return await self.send_control_setting(messages.control_brightness(_clamp(level)))

    async def set_volume(self, level: int) -> bool:
        from inmo_go3.core import messages

        return await self.send_control_setting(messages.control_volume(_clamp(level)))

    async def close(self) -> None:
        session = self._session
        executor = self._executor
        self._session = None
        self._executor = None
        if session is not None:
            # Graceful close (not abort): at shutdown the session is healthy, so
            # a normal CLOSE handshake is fine. Run it off the dedicated executor
            # (which we are tearing down) on the default pool.
            loop = asyncio.get_running_loop()
            with contextlib.suppress(Exception):
                await loop.run_in_executor(None, session.close)
        if executor is not None:
            executor.shutdown(wait=False)


class FakeTranslateWriter:
    """Offline writer: record sends, optionally hang or delay, for fault tests.

    * ``hang=True``  -> ``send`` blocks forever (a client that stops reading /
      a wedged BT link). Proves the reader keeps running and drops oldest.
    * ``delay_s>0``  -> ``send`` is slow. Proves drop-oldest keeps the newest.
    """

    def __init__(
        self, *, hang: bool = False, delay_s: float = 0.0, capture_image: bytes | None = None
    ) -> None:
        self.hang = hang
        self.delay_s = delay_s
        self.opened = False
        self.closed = False
        self.sent: list[DisplayLine] = []
        # Every (source, target) the reader re-pinned, in order, so a test can
        # assert the sidecar reconfigured the ch5 setting on a pair change.
        self.language_pairs: list[tuple[str, str]] = []
        # Every lens display mode the reader applied, in order, so a test can
        # assert the sidecar forwarded a mode change to the writer.
        self.display_modes: list[str] = []
        # Every brightness/volume level the reader applied, in order, so a test
        # can assert the sidecar forwarded a control change to the writer.
        self.brightness_sets: list[int] = []
        self.volume_sets: list[int] = []
        # A synthetic screenshot the capture coordinator gets back, so the
        # capture -> OCR -> publish path is exercised with no Bluetooth.
        self.capture_image = capture_image
        self.captures = 0
        self._release = asyncio.Event()
        self._lock = asyncio.Lock()
        # Inbound GO3 gesture observations staged by _process_inbound and drained
        # by take_gestures, so an offline test can drive the button dispatch path.
        self._pending_gestures: list = []
        # Mirrors _pending_gestures for battery telemetry (see InmoTranslateWriter's
        # _battery/take_battery): only the latest decoded reading is kept.
        self._pending_battery: BatteryReading | None = None
        # Presentation-mode mirror: record the enter/exit calls and every bounded
        # (note, translation) block so a later sidecar test can assert them.
        self._presentation_active = False
        self.presentation_enters = 0
        self.presentation_exits = 0
        self.presentation_blocks: list[tuple[str, str]] = []
        self._presentation_seq = 0

    async def open(self) -> None:
        self.opened = True

    def set_language_pair(self, source_language: str, target_language: str) -> None:
        self.language_pairs.append((source_language, target_language))

    def set_display_mode(self, mode: str) -> None:
        self.display_modes.append(mode)

    async def drain_gestures(self, timeout_s: float = 0.05) -> None:
        return None

    def _process_inbound(self, frames) -> None:
        from .battery import decode_battery
        from .go_key import classify_go_key

        self._pending_gestures.extend(classify_go_key(frames))
        reading = decode_battery(frames)
        if reading is not None:
            self._pending_battery = reading

    def take_gestures(self) -> list:
        pending = self._pending_gestures
        self._pending_gestures = []
        return pending

    def take_battery(self) -> BatteryReading | None:
        pending = self._pending_battery
        self._pending_battery = None
        return pending

    async def send(self, line: DisplayLine) -> SendOutcome:
        import time

        async with self._lock:
            if self.hang:
                await self._release.wait()  # never set unless a test releases it
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            self.sent.append(line)
            return SendOutcome(line=line, delivered=True, ts=time.time(), seq=line.seq)

    async def capture_screenshot(self, deadline_s: float = 2.0) -> bytes | None:
        async with self._lock:
            self.captures += 1
            return self.capture_image

    async def set_brightness(self, level: int) -> bool:
        self.brightness_sets.append(level)
        return True

    async def set_volume(self, level: int) -> bool:
        self.volume_sets.append(level)
        return True

    @property
    def presentation_active(self) -> bool:
        return self._presentation_active

    async def enter_presentation(self) -> None:
        async with self._lock:
            self.presentation_enters += 1
            self._presentation_active = True

    async def send_presentation_block(self, note: str, translation: str) -> SendOutcome:
        import time

        async with self._lock:
            # Bound the columns exactly as the real writer does so the recorded
            # text is what would actually reach the lens.
            top = bound_lens_text(note)
            bottom = bound_lens_text(translation)
            self._presentation_seq += 1
            self.presentation_blocks.append((top, bottom))
            line = DisplayLine(
                segment_id="presentation",
                revision=self._presentation_seq,
                original=top,
                translation=bottom,
                target_language="",
                seq=self._presentation_seq,
            )
            return SendOutcome(
                line=line, delivered=True, ts=time.time(), seq=self._presentation_seq
            )

    async def exit_presentation(self) -> None:
        async with self._lock:
            self.presentation_exits += 1
            self._presentation_active = False

    def release(self) -> None:
        """Let a hung send proceed (test hook)."""
        self._release.set()

    async def close(self) -> None:
        self.closed = True
