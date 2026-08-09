"""Glasses mic -> Opus decode -> PipeWire virtual source -> meeting-scribe ASR.

A straight-line, synchronous pump (no asyncio needed): prepare the source, bring
up the virtual mic, point meeting-scribe at it, then for each ``AudioData`` from
ch5 decode Opus to PCM and write it into the virtual sink, subject to the
half-duplex gate (a stub today, wired by workstream B).
"""

from __future__ import annotations

import logging
import struct
import subprocess
from pathlib import Path

from .audio_source import FakeAudioSource, Go3AudioSource, InmoMicSource
from .config import MicBridgeConfig
from .half_duplex import HalfDuplexGate
from .opus_decode import OpusMicDecoder, silence_decoder
from .pipewire_mic import PipeWireVirtualMic

logger = logging.getLogger(__name__)


class MicBridge:
    """Own the source, decoder, virtual mic, and the meeting-scribe route."""

    def __init__(
        self,
        cfg: MicBridgeConfig,
        source: Go3AudioSource,
        mic: PipeWireVirtualMic,
        decoder: OpusMicDecoder,
        gate: HalfDuplexGate | None = None,
    ) -> None:
        self.cfg = cfg
        self.source = source
        self.mic = mic
        self.decoder = decoder
        self.gate = gate or HalfDuplexGate()
        self.messages_pumped = 0
        self.pcm_bytes = 0
        self.suppressed_messages = 0
        self._capture = None
        if cfg.capture_path:
            path = Path(cfg.capture_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._capture = path.open("wb")

    def _run_ms(self, *args: str) -> None:
        argv = [self.cfg.ms_cli, "audio", "route", *args]
        if self.cfg.dry_run:
            logger.info("[dry-run] would run: %s", " ".join(argv))
            return
        try:
            subprocess.run(argv, check=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("meeting-scribe route command failed (%s): %s", " ".join(argv), exc)

    def route_meeting_scribe(self) -> None:
        """Point meeting-scribe's ServerMicCapture at our virtual source."""
        if not self.cfg.route_meeting_scribe:
            return
        self._run_ms("--mic-node", self.cfg.mic_source_node, "--use-mic")

    def unroute_meeting_scribe(self) -> None:
        """Disable server-side mic capture (best-effort, on shutdown)."""
        if not self.cfg.route_meeting_scribe:
            return
        self._run_ms("--no-use-mic")

    def run(self, *, max_messages: int | None = None) -> None:
        """Prepare, bring up, route, then pump until stopped or ``max_messages``."""
        self.source.prepare()
        self.mic.start()
        self.route_meeting_scribe()
        logger.info(
            "mic bridge running: node=%s (dry_run=%s)", self.cfg.mic_source_node, self.cfg.dry_run
        )
        try:
            for audiodata in self.source.frames():
                if self._capture is not None:
                    # Length-prefixed record: <I little-endian> + AudioData bytes.
                    self._capture.write(struct.pack("<I", len(audiodata)) + audiodata)
                pcm = self.decoder.feed(audiodata)
                if self.gate.mic_open:
                    self.mic.write(pcm)
                    self.pcm_bytes += len(pcm)
                else:
                    self.suppressed_messages += 1  # half-duplex: TTS playing (workstream B)
                self.messages_pumped += 1
                if max_messages is not None and self.messages_pumped >= max_messages:
                    break
        finally:
            self.stop()

    def stop(self) -> None:
        self.unroute_meeting_scribe()
        self.mic.stop()
        self.source.close()
        if self._capture is not None:
            self._capture.close()
            self._capture = None
        logger.info(
            "mic bridge stopped: messages=%d pcm_bytes=%d suppressed=%d decode_errors=%d",
            self.messages_pumped,
            self.pcm_bytes,
            self.suppressed_messages,
            self.decoder.decode_errors,
        )


def build_mic_bridge(cfg: MicBridgeConfig, *, mac: str | None = None) -> MicBridge:
    """Wire a MicBridge for the active mode (real hardware vs dry-run)."""
    mic = PipeWireVirtualMic(
        source_node=cfg.mic_source_node,
        sink_node=cfg.mic_sink_node,
        sample_rate=cfg.sample_rate,
        channels=cfg.channels,
        dry_run=cfg.dry_run,
    )
    gate = HalfDuplexGate()
    if cfg.dry_run:
        source: Go3AudioSource = FakeAudioSource(sample_rate=cfg.sample_rate, channels=cfg.channels)
        decoder = OpusMicDecoder(
            sample_rate=cfg.sample_rate,
            channels=cfg.channels,
            packet_decoder=silence_decoder(cfg.sample_rate, cfg.channels),
        )
        return MicBridge(cfg, source, mic, decoder, gate)
    if mac is None:
        raise ValueError("a target MAC is required for a live (non-dry-run) mic bridge")
    source = InmoMicSource(
        mac=mac,
        source_language=cfg.source_language,
        target_language=cfg.target_language,
        pickup=cfg.pickup,
        mode=cfg.mode,
    )
    decoder = OpusMicDecoder(sample_rate=cfg.sample_rate, channels=cfg.channels)
    return MicBridge(cfg, source, mic, decoder, gate)
