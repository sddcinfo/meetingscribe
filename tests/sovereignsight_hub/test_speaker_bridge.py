"""SpeakerBridge: end-to-end offline pump, mic suppression, barge-in, routing."""

from __future__ import annotations

from sovereignsight_hub.audio_out import FakeAudioOutSink, SpeakerRoute
from sovereignsight_hub.config import SpeakerBridgeConfig
from sovereignsight_hub.half_duplex import HalfDuplexGate
from sovereignsight_hub.opus_encode import OpusTtsEncoder, null_encoder
from sovereignsight_hub.speaker_bridge import SpeakerBridge, build_speaker_bridge
from sovereignsight_hub.tts_source import FakeTtsSource


def _bridge(sink, gate, *, route=SpeakerRoute.INTERNAL):
    cfg = SpeakerBridgeConfig(dry_run=True)
    tts = FakeTtsSource(sample_rate=16000, ms_per_char=60, min_ms=200, chunk_ms=20)
    enc = OpusTtsEncoder(
        sample_rate=16000, frame_ms=20, packets_per_message=1, packet_encoder=null_encoder(16000, 1)
    )
    return SpeakerBridge(cfg, tts, enc, sink, gate, route=route)


def test_say_produces_messages_and_reopens_mic():
    gate = HalfDuplexGate()
    sink = FakeAudioOutSink()
    bridge = _bridge(sink, gate)
    stats = bridge.say("hello there")
    assert stats.messages_sent > 0
    assert stats.packets_encoded == sink.messages_sent
    assert stats.cancelled is False
    assert gate.mic_open is True  # playback ended, mic reopened


def test_mic_is_suppressed_while_each_frame_is_sent():
    gate = HalfDuplexGate()

    class AssertingSink(FakeAudioOutSink):
        def send(self, audiodata: bytes) -> None:
            # The gate must show playback active (mic shut) at every send.
            assert gate.playback_active is True
            assert gate.mic_open is False
            super().send(audiodata)

    bridge = _bridge(AssertingSink(), gate)
    bridge.say("mic check")
    assert gate.mic_open is True


def test_barge_in_stops_sending_early():
    gate = HalfDuplexGate()

    class BargingSink(FakeAudioOutSink):
        def send(self, audiodata: bytes) -> None:
            super().send(audiodata)
            if self.messages_sent == 1:
                gate.barge_in()  # the wearer talks over the reply

    sink = BargingSink()
    bridge = _bridge(sink, gate)
    stats = bridge.say("a much longer sentence to be interrupted")
    assert stats.cancelled is True
    assert sink.messages_sent == 1  # nothing sent after the barge-in
    assert gate.mic_open is True


def test_direction_self_routes_external():
    sink = FakeAudioOutSink()
    bridge = _bridge(sink, HalfDuplexGate())
    bridge.say("my reply", direction="self")
    assert sink.route is SpeakerRoute.EXTERNAL


def test_direction_other_routes_internal():
    sink = FakeAudioOutSink()
    bridge = _bridge(sink, HalfDuplexGate(), route=SpeakerRoute.EXTERNAL)
    bridge.say("their line", direction="other")
    assert sink.route is SpeakerRoute.INTERNAL


def test_build_speaker_bridge_dry_run_wires_fakes():
    cfg = SpeakerBridgeConfig(dry_run=True, direction="self")
    bridge = build_speaker_bridge(cfg)
    assert isinstance(bridge.sink, FakeAudioOutSink)
    assert bridge.route is SpeakerRoute.EXTERNAL
    stats = bridge.say("hi")
    assert stats.messages_sent > 0


def test_build_speaker_bridge_live_requires_mac():
    cfg = SpeakerBridgeConfig(dry_run=False)
    try:
        build_speaker_bridge(cfg, mac=None)
    except ValueError:
        return
    raise AssertionError("expected ValueError without a MAC on the live path")
