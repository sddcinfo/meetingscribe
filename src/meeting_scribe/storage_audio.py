"""Audio writers (PCM) - extracted from storage.py."""

from __future__ import annotations

import logging
import multiprocessing
import multiprocessing.connection
import os
from pathlib import Path

logger = logging.getLogger("meeting_scribe.storage")


def reconnection_gap_bytes(
    *, elapsed_ms: int, last_elapsed_ms: int, pcm_len: int, bytes_per_sec: int, chunk_count: int
) -> int:
    """Silence bytes a >10s reconnection gap inserts before this chunk.

    Shared by ``AudioWriter`` (the child process, which actually writes the
    silence) and ``AudioWriterProcess`` (the parent, which must add the SAME
    count to its byte counter). The parent's ``total_bytes`` / ``current_offset``
    feed the ASR sample-offset alignment, so if the parent counts only the chunk
    bytes while the child also wrote gap silence, every post-gap transcript is
    mis-stamped. Keeping this a PURE function of the inputs both sides already
    track (in lockstep, since the parent forwards every write to the child) is
    what guarantees they never drift. Returns 0 when there is no qualifying gap.
    """
    if last_elapsed_ms <= 0:
        return 0
    elapsed_jump = elapsed_ms - last_elapsed_ms
    if not (elapsed_jump > 10000 and chunk_count > 1):
        return 0
    gap_ms = elapsed_jump - int(pcm_len / bytes_per_sec * 1000)
    if gap_ms <= 0:
        return 0
    gap_bytes = int(gap_ms / 1000 * bytes_per_sec)
    gap_bytes -= gap_bytes % 2  # keep s16le alignment
    return max(0, gap_bytes)


class AudioWriter:
    """Time-aligned PCM writer for meeting audio recording.

    Uses absolute seeking to handle disconnects gracefully.
    If a gap occurs (client disconnect), the gap is filled with silence
    so that byte_offset always equals (ms / 1000) * 32000.
    """

    def __init__(self, path: Path, sample_rate: int = 16000, append: bool = False) -> None:
        self._path = path
        flags = os.O_WRONLY | os.O_CREAT | (0 if append else os.O_TRUNC)
        self._fd = os.open(str(path), flags, 0o600)
        self._sample_rate = sample_rate
        self._bytes_per_sec = sample_rate * 2  # s16le = 2 bytes/sample
        self._total_written = os.path.getsize(str(path)) if append else 0
        if append and self._total_written > 0:
            os.lseek(self._fd, 0, os.SEEK_END)
        self._closed = False
        # Drift detection
        self._chunk_count = 0
        self._first_chunk_size = 0
        self._last_elapsed_ms = 0
        self._expected_offset = 0  # accumulated from chunk sizes
        self._drift_ms = 0.0
        self._drift_warnings = 0

    def write_at(self, pcm: bytes, elapsed_ms: int) -> None:
        """Append PCM bytes as they arrive - no zero-gap filling.

        Earlier versions computed `target_offset = elapsed_ms * bytes_per_sec`
        from wall clock and filled any gap with zeros. That was a disaster
        for audio quality: any WebSocket latency, browser jitter, or main-thread
        stall produced a large zero run in the recording, making the playback
        sound choppy and cutting in and out (12% of a real meeting was
        zero-filled in the test case).

        The fix: just append. Wall-clock drift is still tracked for logging,
        but the audio stream itself is cumulative chunks in order - the same
        bytes the ASR backend receives.

        Large reconnection gaps (>10 s between chunks) DO insert proportional
        silence, because losing 10+ seconds of chunks is a real dropout and
        we need to preserve timing for the transcript. The 10 s threshold
        is set well above the worst-case event-loop stall (~2.5 s) so
        routine hiccups don't trigger false silence padding - that was the
        root cause of the 20% zero-fill + 88 fake silence stretches seen
        in meeting 18984813.
        """
        if self._closed:
            return
        if len(pcm) % 2 != 0:
            return  # Invalid s16le data

        current_size = os.fstat(self._fd).st_size

        # Only fill on genuinely LONG reconnection gaps. 10 s is well above
        # any server-side stall (event loop + GC + container restart all
        # fit under it) and well below any human-perceptible outage.
        elapsed_jump = elapsed_ms - self._last_elapsed_ms if self._last_elapsed_ms > 0 else 0
        is_reconnection_gap = elapsed_jump > 10000 and self._chunk_count > 1
        # Same computation the parent AudioWriterProcess uses for its counter.
        gap_bytes = reconnection_gap_bytes(
            elapsed_ms=elapsed_ms,
            last_elapsed_ms=self._last_elapsed_ms,
            pcm_len=len(pcm),
            bytes_per_sec=self._bytes_per_sec,
            chunk_count=self._chunk_count,
        )
        if gap_bytes > 0:
            os.lseek(self._fd, current_size, os.SEEK_SET)
            os.write(self._fd, b"\x00" * gap_bytes)
            current_size += gap_bytes
            logger.info(
                "Audio writer: reconnection gap filled with %.1fs silence",
                gap_bytes / self._bytes_per_sec,
            )

        # Append the new chunk; position is never calculated from wall clock.
        os.lseek(self._fd, current_size, os.SEEK_SET)
        os.write(self._fd, pcm)
        self._total_written = current_size + len(pcm)

        # Drift tracking for logging only (does NOT affect where bytes land)
        if self._chunk_count == 0:
            self._first_chunk_size = len(pcm)
        self._chunk_count += 1
        self._last_elapsed_ms = elapsed_ms

        if not is_reconnection_gap and self._first_chunk_size > 0:
            self._expected_offset += len(pcm)
            # How far behind wall clock are we?
            wall_clock_offset = int(elapsed_ms / 1000 * self._bytes_per_sec)
            drift_bytes = wall_clock_offset - self._expected_offset
            self._drift_ms = drift_bytes / self._bytes_per_sec * 1000
            if self._drift_ms > 1000 and self._drift_warnings < 10:
                self._drift_warnings += 1
                logger.warning(
                    "Audio clock drift: %.0fms behind wall clock "
                    "(cumulative %d bytes vs wall %d bytes) - chunks arriving slower than real-time",
                    self._drift_ms,
                    self._expected_offset,
                    wall_clock_offset,
                )
        elif is_reconnection_gap:
            self._expected_offset = current_size + len(pcm)

    @property
    def drift_ms(self) -> float:
        """Current drift in milliseconds (gap-adjusted)."""
        return self._drift_ms

    @property
    def current_offset(self) -> int:
        """Current write position in recording.pcm - the byte offset
        that the next write will start from.

        W6a uses this to mark the boundary of a recovery window: when
        the ASR watchdog escalates, the supervisor reads from the
        earliest unresolved submission's offset up to the current
        offset (which keeps growing while live audio is suppressed)
        and replays that range through the recovered backend.

        recording.pcm is the canonical archive of meeting audio
        regardless of recovery state - the writer keeps appending
        every chunk while the ASR backend's live submissions are
        suppressed during RECOVERY_PENDING / REPLAYING."""
        return self._total_written

    def write_append(self, pcm: bytes) -> None:
        """Simple append (when time tracking is not needed)."""
        if self._closed:
            return
        os.lseek(self._fd, 0, os.SEEK_END)
        os.write(self._fd, pcm)
        self._total_written += len(pcm)

    @property
    def total_bytes(self) -> int:
        if self._closed:
            return self._total_written
        return os.fstat(self._fd).st_size

    @property
    def duration_ms(self) -> int:
        return int(self.total_bytes / self._bytes_per_sec * 1000)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            os.fdatasync(self._fd)
        except AttributeError:
            os.fsync(self._fd)
        os.close(self._fd)
        logger.info("Audio recording closed: %s (%.1fs)", self._path, self.duration_ms / 1000)


class AudioWriterProcess:
    """Crash-resilient audio writer that runs in a separate process.

    The writer process owns the file descriptor and survives crashes in the
    main server process. Audio chunks are sent over a multiprocessing Pipe.
    If the main process dies, the writer detects pipe EOF, fsyncs, and exits.

    Usage::

        writer = AudioWriterProcess(path)
        writer.start()
        writer.write_at(pcm_bytes, elapsed_ms)  # non-blocking send over pipe
        writer.close()                           # graceful shutdown
    """

    # Sentinel values for pipe protocol
    _CMD_WRITE_AT = 0
    _CMD_CLOSE = 1

    def __init__(self, path: Path, sample_rate: int = 16000, append: bool = False) -> None:
        self._path = path
        self._sample_rate = sample_rate
        self._append = append
        self._process: multiprocessing.Process | None = None
        self._pipe: multiprocessing.connection.Connection | None = None
        self._started = False
        # On append mode, mirror the existing file size so callers that
        # read ``total_bytes`` for sample-offset alignment get the TRUE
        # audio-file position, not a post-restart zero. Without this,
        # ASR timestamps after a meeting resume collide with the
        # original transcript at t=0.
        self._total_written = (
            os.path.getsize(str(path)) if (append and os.path.exists(str(path))) else 0
        )
        self._bytes_per_sec = sample_rate * 2  # s16le, matches the child writer
        self._last_elapsed_ms = 0
        # Mirrors the child's chunk counter so this side computes the identical
        # reconnection-gap byte count (the gap only triggers from the 3rd chunk).
        self._chunk_count = 0

    def start(self) -> None:
        """Spawn the writer process."""
        import multiprocessing

        parent_conn, child_conn = multiprocessing.Pipe()
        self._pipe = parent_conn
        self._process = multiprocessing.Process(
            target=self._writer_loop,
            args=(child_conn, self._path, self._sample_rate, self._append),
            daemon=False,  # survives parent crash
            name="audio-writer",
        )
        self._process.start()
        child_conn.close()  # parent doesn't need the child end
        self._started = True

    @staticmethod
    def _writer_loop(
        conn: multiprocessing.connection.Connection,
        path: Path,
        sample_rate: int,
        append: bool,
    ) -> None:
        """Run in child process - write audio chunks until pipe closes."""
        import signal

        # Ignore SIGTERM/SIGINT from parent - we want to finish writing
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)

        writer = AudioWriter(path, sample_rate=sample_rate, append=append)
        try:
            while True:
                try:
                    if not conn.poll(timeout=2.0):
                        if os.getppid() == 1:
                            # Parent died - orphaned. Flush and exit.
                            break
                        continue
                    msg = conn.recv()
                except EOFError, BrokenPipeError, OSError:
                    # Pipe closed - parent died or called close
                    break

                if msg[0] == AudioWriterProcess._CMD_WRITE_AT:
                    writer.write_at(msg[1], msg[2])
                elif msg[0] == AudioWriterProcess._CMD_CLOSE:
                    break
        finally:
            writer.close()

    def write_at(self, pcm: bytes, elapsed_ms: int) -> None:
        """Send a write command to the writer process (non-blocking)."""
        if not self._started or self._pipe is None:
            return
        try:
            self._pipe.send((self._CMD_WRITE_AT, pcm, elapsed_ms))
            # Account for any reconnection-gap silence the child writes, so this
            # counter stays equal to the real on-disk size (else post-gap ASR
            # offsets are short by the gap). Compute BEFORE updating the trackers,
            # exactly as the child does.
            gap_bytes = reconnection_gap_bytes(
                elapsed_ms=elapsed_ms,
                last_elapsed_ms=self._last_elapsed_ms,
                pcm_len=len(pcm),
                bytes_per_sec=self._bytes_per_sec,
                chunk_count=self._chunk_count,
            )
            self._total_written += gap_bytes + len(pcm)
            self._chunk_count += 1
            self._last_elapsed_ms = elapsed_ms
        except BrokenPipeError, OSError:
            logger.warning("Audio writer process pipe broken - audio may be lost")
            self._started = False

    @property
    def duration_ms(self) -> int:
        """Estimated duration based on bytes sent."""
        bytes_per_sec = self._sample_rate * 2
        return int(self._total_written / bytes_per_sec * 1000) if bytes_per_sec else 0

    @property
    def total_bytes(self) -> int:
        return self._total_written

    @property
    def current_offset(self) -> int:
        """Current write position - see AudioWriter.current_offset.
        AudioWriterProcess shares the same byte-counter contract."""
        return self._total_written

    def close(self) -> None:
        """Gracefully shut down the writer process."""
        if not self._started:
            return
        self._started = False
        if self._pipe:
            try:
                self._pipe.send((self._CMD_CLOSE,))
            except BrokenPipeError, OSError:
                pass
            self._pipe.close()
            self._pipe = None
        if self._process and self._process.is_alive():
            self._process.join(timeout=5)
            if self._process.is_alive():
                self._process.terminate()
                self._process.join(timeout=2)
        self._process = None
        logger.info("Audio writer process closed: %s (%.1fs)", self._path, self.duration_ms / 1000)

    @property
    def is_alive(self) -> bool:
        """Check if the writer process is still running."""
        return bool(self._process and self._process.is_alive())


class NoOpAudioWriter:
    """Drop-all audio writer used for Privacy-Mode (ephemeral) meetings.

    Implements the subset of the writer surface the server touches
    (``write_at`` / ``close`` / ``total_bytes`` / ``duration_ms``) so raw
    mic audio is never written to disk - not even to the scratch tree. The
    live ASR path is unaffected (it receives the same frames in memory);
    only the on-disk ``recording.pcm`` is suppressed.
    """

    def write_at(self, pcm: bytes, elapsed_ms: int) -> None:
        return None

    def close(self) -> None:
        return None

    @property
    def total_bytes(self) -> int:
        return 0

    @property
    def duration_ms(self) -> int:
        return 0
