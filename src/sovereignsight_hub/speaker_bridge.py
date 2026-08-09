"""meeting-scribe TTS -> Opus encode -> ch5 AudioData -> glasses speaker.

The mirror of :class:`mic_bridge.MicBridge`. Where the mic bridge decodes ch5
audio into meeting-scribe, this bridge pulls synthesized speech out of
meeting-scribe, encodes it to the GO3 Opus/AudioData wire form, and sends it to
the glasses' speaker, suppressing the mic for the duration (half-duplex) so the
TTS does not feed back into ASR.

A straight-line synchronous pump: open the sink (which selects the speaker
route), then for each PCM chunk from the TTS source, encode to AudioData
submessages and send them, honouring a barge-in cancel between sends. Everything
runs offline behind ``--dry-run`` (fake TTS + fake sink + null encoder).
"""

from __future__ import annotations

import logging

from .audio_out import (
    AudioOutSink,
    FakeAudioOutSink,
    InmoAudioOutSink,
    SpeakerRoute,
    parse_route,
    route_for_direction,
)
from .config import SpeakerBridgeConfig
from .half_duplex import HalfDuplexGate
from .opus_encode import OpusTtsEncoder, make_opuslib_encoder, null_encoder
from .tts_source import FakeTtsSource, MeetingScribeTtsSource, TtsSource

logger = logging.getLogger(__name__)


class SpeakerStats:
    """The tally a :meth:`SpeakerBridge.say` returns, for the CLI + tests."""

    def __init__(self) -> None:
        self.messages_sent = 0
        self.packets_encoded = 0
        self.pcm_bytes = 0
        self.cancelled = False

    def __repr__(self) -> str:
        return (
            f"SpeakerStats(messages_sent={self.messages_sent}, packets_encoded={self.packets_encoded}, "
            f"pcm_bytes={self.pcm_bytes}, cancelled={self.cancelled})"
        )


class SpeakerBridge:
    """Own the TTS source, encoder, audio-out sink, half-duplex gate, and route."""

    def __init__(
        self,
        cfg: SpeakerBridgeConfig,
        tts: TtsSource,
        encoder: OpusTtsEncoder,
        sink: AudioOutSink,
        gate: HalfDuplexGate | None = None,
        route: SpeakerRoute = SpeakerRoute.INTERNAL,
    ) -> None:
        self.cfg = cfg
        self.tts = tts
        self.encoder = encoder
        self.sink = sink
        self.gate = gate or HalfDuplexGate()
        self.route = route

    def _estimate_duration_s(self, text: str) -> float:
        """Rough utterance length, to size the half-duplex suppression window.

        A generous estimate is safe: the mic reopens on ``end_playback`` anyway,
        and the deadline is only the safety net against a lost end signal.
        """
        return max(0.5, len(text) * self.cfg.ms_per_char / 1000.0)

    def say(
        self, text: str, *, direction: str | None = None, route: SpeakerRoute | None = None
    ) -> SpeakerStats:
        """Synthesize ``text`` and play it out the resolved speaker route.

        ``direction`` ("self"/"other") wins over ``route`` when given, so a caller
        can say "this is the other party's line" and get the internal speaker.
        Suppresses the mic for the utterance and stops early on a barge-in.
        """
        resolved = route or (route_for_direction(direction) if direction else self.route)
        self.sink.route = resolved
        stats = SpeakerStats()
        self.gate.begin_playback(self._estimate_duration_s(text))
        self.sink.open()
        logger.info(
            "tts say: chars=%d route=%s -> %s",
            len(text),
            resolved.value,
            resolved.target_description,
        )
        try:
            for pcm in self.tts.synthesize(text):
                stats.pcm_bytes += len(pcm)
                for audiodata in self.encoder.encode(pcm):
                    if self.gate.cancelled:
                        stats.cancelled = True
                        break
                    self.sink.send(audiodata)
                    stats.messages_sent += 1
                if stats.cancelled:
                    break
            if not stats.cancelled:
                for audiodata in self.encoder.flush():
                    self.sink.send(audiodata)
                    stats.messages_sent += 1
        finally:
            stats.packets_encoded = self.encoder.packets_encoded
            self.gate.end_playback()
            self.sink.close()
        logger.info("tts say done: %r", stats)
        return stats


def build_speaker_bridge(cfg: SpeakerBridgeConfig, *, mac: str | None = None) -> SpeakerBridge:
    """Wire a SpeakerBridge for the active mode (real service/hardware vs dry-run)."""
    route = route_for_direction(cfg.direction) if cfg.direction else parse_route(cfg.route)
    gate = HalfDuplexGate()
    if cfg.dry_run:
        tts: TtsSource = FakeTtsSource(
            sample_rate=cfg.sample_rate, channels=cfg.channels, ms_per_char=cfg.ms_per_char
        )
        encoder = OpusTtsEncoder(
            sample_rate=cfg.sample_rate,
            channels=cfg.channels,
            frame_ms=cfg.frame_ms,
            packets_per_message=cfg.packets_per_message,
            packet_encoder=null_encoder(cfg.sample_rate, cfg.channels, cfg.frame_ms),
        )
        sink: AudioOutSink = FakeAudioOutSink(route=route)
        return SpeakerBridge(cfg, tts, encoder, sink, gate, route)
    if mac is None:
        raise ValueError("a target MAC is required for a live (non-dry-run) speaker bridge")
    tts = MeetingScribeTtsSource(
        tts_url=cfg.tts_url,
        voice=cfg.voice,
        language=cfg.language,
        out_sample_rate=cfg.sample_rate,
        tts_sample_rate=cfg.tts_sample_rate,
        channels=cfg.channels,
        request_timeout_s=cfg.request_timeout_s,
    )
    encoder = OpusTtsEncoder(
        sample_rate=cfg.sample_rate,
        channels=cfg.channels,
        frame_ms=cfg.frame_ms,
        packets_per_message=cfg.packets_per_message,
        packet_encoder=make_opuslib_encoder(cfg.sample_rate, cfg.channels),
    )
    sink = InmoAudioOutSink(mac=mac, route=route)
    return SpeakerBridge(cfg, tts, encoder, sink, gate, route)
