"""A PipeWire virtual microphone the decoded GO3 audio is pumped into.

A ``pw-loopback`` instance presents two nodes and copies one to the other:

* a sink named ``<sink_node>`` we write PCM into (via ``pw-cat --playback``),
* a source named ``<source_node>`` meeting-scribe captures from.

meeting-scribe is then pointed at ``<source_node>`` with
``meeting-scribe audio route --mic-node <source_node> --use-mic`` and its
``ServerMicCapture`` runs ``pw-record --target=<source_node>``.

NEEDS HARDWARE/HOST VALIDATION: the exact pw-loopback node topology and property
names are validated against the running PipeWire graph on the GB10 (see README).
``--dry-run`` builds and logs every command instead of spawning it, so the wiring
is inspectable offline. The Opus stream is 16 kHz mono, so no resample happens
here; meeting-scribe resamples per its own capture rate.
"""

from __future__ import annotations

import logging
import subprocess

logger = logging.getLogger(__name__)


class PipeWireVirtualMic:
    """Own the pw-loopback node pair and the pw-cat PCM feed."""

    def __init__(
        self,
        *,
        source_node: str,
        sink_node: str,
        sample_rate: int = 16000,
        channels: int = 1,
        dry_run: bool = False,
    ) -> None:
        self.source_node = source_node
        self.sink_node = sink_node
        self.sample_rate = sample_rate
        self.channels = channels
        self.dry_run = dry_run
        self._loopback: subprocess.Popen[bytes] | None = None
        self._feed: subprocess.Popen[bytes] | None = None
        self.bytes_written = 0

    def loopback_argv(self) -> list[str]:
        """The pw-loopback command that creates the sink<-source virtual mic."""
        return [
            "pw-loopback",
            f"--capture-props=media.class=Audio/Sink node.name={self.sink_node} "
            f"node.description=SovereignSight-GO3-in audio.rate={self.sample_rate} "
            f"audio.channels={self.channels}",
            f"--playback-props=media.class=Audio/Source node.name={self.source_node} "
            f"node.description=SovereignSight-GO3-mic audio.rate={self.sample_rate} "
            f"audio.channels={self.channels}",
        ]

    def feed_argv(self) -> list[str]:
        """The pw-cat command that plays PCM from stdin into the virtual sink."""
        return [
            "pw-cat",
            "--playback",
            f"--target={self.sink_node}",
            "--format=s16",
            f"--rate={self.sample_rate}",
            f"--channels={self.channels}",
            "-",
        ]

    def start(self) -> None:
        """Spawn pw-loopback then the pw-cat feed. In dry-run, just log both."""
        if self.dry_run:
            logger.info("[dry-run] would run: %s", " ".join(self.loopback_argv()))
            logger.info("[dry-run] would run: %s", " ".join(self.feed_argv()))
            return
        self._loopback = subprocess.Popen(self.loopback_argv())
        self._feed = subprocess.Popen(
            self.feed_argv(),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        logger.info(
            "pipewire virtual mic up: sink=%s source=%s rate=%d",
            self.sink_node,
            self.source_node,
            self.sample_rate,
        )

    def write(self, pcm: bytes) -> None:
        """Push one PCM chunk into the virtual sink. No-op in dry-run."""
        if not pcm:
            return
        self.bytes_written += len(pcm)
        if self.dry_run:
            return
        if self._feed is None or self._feed.stdin is None:
            raise RuntimeError("pipewire virtual mic not started")
        self._feed.stdin.write(pcm)
        self._feed.stdin.flush()

    def stop(self) -> None:
        """Tear down the pw-cat feed and pw-loopback. Idempotent."""
        for proc in (self._feed, self._loopback):
            if proc is None:
                continue
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except OSError, subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
        self._feed = None
        self._loopback = None

    def __enter__(self) -> PipeWireVirtualMic:
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()
