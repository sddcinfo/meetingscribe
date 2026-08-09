"""Fragment reassembly, AUDIO-envelope extraction, and the offline fake source."""

from __future__ import annotations

from pb_helpers import build_audio_envelope, build_nonaudio_envelope

from sovereignsight_hub.audio_source import (
    AudioReassembler,
    FakeAudioSource,
    extract_audiodata,
)
from sovereignsight_hub.opus_decode import parse_audiodata


def test_reassembler_single_fragment_passthrough():
    r = AudioReassembler()
    assert r.add(packet_id=1, total_packets=1, current_packet=0, payload=b"whole") == b"whole"


def test_reassembler_joins_in_order():
    r = AudioReassembler()
    assert r.add(packet_id=7, total_packets=3, current_packet=0, payload=b"aa") is None
    assert r.add(packet_id=7, total_packets=3, current_packet=2, payload=b"cc") is None
    assert r.add(packet_id=7, total_packets=3, current_packet=1, payload=b"bb") == b"aabbcc"


def test_extract_audiodata_returns_field3_for_audio_msg():
    env = build_audio_envelope(b"AUDIO-SUBMESSAGE")
    assert extract_audiodata(env) == b"AUDIO-SUBMESSAGE"


def test_extract_audiodata_ignores_nonaudio_msg():
    env = build_nonaudio_envelope(b"AUDIO-SUBMESSAGE", msg_type=8)
    assert extract_audiodata(env) is None


def test_fake_source_yields_parseable_audiodata():
    source = FakeAudioSource(
        sample_rate=16000,
        channels=1,
        message_count=4,
        frames_per_message=2,
        frame_bytes=10,
        interval_s=0.0,
    )
    source.prepare()
    frames = list(source.frames())
    assert len(frames) == 4
    for audiodata in frames:
        msg = parse_audiodata(audiodata)
        assert msg.sample_rate == 16000
        assert msg.channels == 1
        packets = msg.packets()
        assert len(packets) == 2
        assert all(len(p) == 10 for p in packets)
