"""PCM -> Opus -> AudioData encode, the mirror of the mic-side decode.

The framing/packing is locked here with a fake per-frame encoder (no libopus),
and a real libopus PCM<->Opus roundtrip runs when opuslib is installed. These are
the DECOMPILE-derived encode assumptions the hardware step validates.
"""

from __future__ import annotations

import pytest

from sovereignsight_hub.audio_source import extract_audiodata
from sovereignsight_hub.opus_decode import OpusMicDecoder, parse_audiodata
from sovereignsight_hub.opus_encode import (
    OpusTtsEncoder,
    build_audiodata,
    null_encoder,
    wrap_audio_envelope,
)


def _tag_encoder():
    """A fake encoder: one packet per frame, distinct length by first byte."""
    return lambda frame: b"OP" + bytes([frame[0] & 0xFF]) * (1 + (frame[0] % 3))


def test_build_audiodata_is_parseable_by_decode_side():
    packets = [b"AAAA", b"BB", b"CCCCCC"]
    ad = build_audiodata(packets, sample_rate=16000, channels=1)
    msg = parse_audiodata(ad)
    assert msg.sample_rate == 16000
    assert msg.channels == 1
    assert msg.frame_lengths == [4, 2, 6]
    assert msg.packets() == packets


def test_build_audiodata_empty_has_header_only():
    ad = build_audiodata([], sample_rate=16000, channels=1)
    assert parse_audiodata(ad).packets() == []


def test_wrap_audio_envelope_extractable():
    ad = build_audiodata([b"XYZ"], sample_rate=16000, channels=1)
    env = wrap_audio_envelope(ad)
    assert extract_audiodata(env) == ad


def test_encoder_frames_and_packs_to_messages():
    # frame = 20 ms @ 16 kHz mono = 320 samples * 2 bytes = 640 bytes.
    enc = OpusTtsEncoder(packets_per_message=2, packet_encoder=_tag_encoder())
    assert enc.frame_bytes == 640
    # 5 whole frames of distinct first bytes.
    pcm = b"".join(bytes([i]) + b"\x00" * 639 for i in range(5))
    messages = enc.encode(pcm)
    # 5 packets, 2 per message -> 2 full messages now, 1 packet buffered.
    assert len(messages) == 2
    assert enc.packets_encoded == 5
    tail = enc.flush()
    assert len(tail) == 1  # the buffered 5th packet
    # Every emitted message round-trips through the decode-side parser.
    all_packets: list[bytes] = []
    for ad in messages + tail:
        all_packets.extend(parse_audiodata(ad).packets())
    assert len(all_packets) == 5


def test_encoder_carries_partial_frame_across_calls():
    enc = OpusTtsEncoder(packets_per_message=1, packet_encoder=_tag_encoder())
    # 1.5 frames then 0.5 frame -> exactly 2 whole frames encoded, nothing lost.
    assert len(enc.encode(b"\x01" * 960)) == 1  # 1 whole frame (640) + 320 residual
    assert enc.packets_encoded == 1
    assert len(enc.encode(b"\x02" * 320)) == 1  # residual 320 + 320 = one more frame
    assert enc.packets_encoded == 2
    assert enc.flush() == []  # no residual left


def test_flush_pads_short_final_frame():
    enc = OpusTtsEncoder(packets_per_message=1, packet_encoder=_tag_encoder())
    enc.encode(b"\x07" * 100)  # well under one frame
    assert enc.packets_encoded == 0
    tail = enc.flush()
    assert len(tail) == 1
    assert enc.packets_encoded == 1


def test_encoder_skips_bad_frame_and_continues():
    def flaky(frame: bytes) -> bytes:
        if frame[0] == 0xFF:
            raise ValueError("bad frame")
        return b"ok"

    enc = OpusTtsEncoder(packets_per_message=1, packet_encoder=flaky)
    enc.encode(b"\x01" * 640 + b"\xff" * 640 + b"\x02" * 640)
    enc.flush()
    assert enc.encode_errors == 1
    assert enc.packets_encoded == 2


def test_null_encoder_dry_run_wiring():
    enc = OpusTtsEncoder(packets_per_message=3, packet_encoder=null_encoder(16000, 1))
    messages = enc.encode(b"\x05" * (640 * 3))
    assert len(messages) == 1
    assert parse_audiodata(messages[0]).packets()  # non-empty, splits cleanly


def test_packets_per_message_must_be_positive():
    with pytest.raises(ValueError):
        OpusTtsEncoder(packets_per_message=0, packet_encoder=_tag_encoder())


def test_opuslib_pcm_opus_audiodata_roundtrip():
    """Real libopus encode -> AudioData -> the existing mic-side decode."""
    opuslib = pytest.importorskip("opuslib")
    try:
        opuslib.Encoder(16000, 1, "voip")
    except Exception as exc:  # pragma: no cover - missing system libopus
        pytest.skip(f"libopus unavailable: {exc}")
    frame_samples = 320  # 20 ms @ 16 kHz
    # 3 whole frames of a constant tone.
    pcm_in = b"\x10\x00" * (frame_samples * 3)
    enc = OpusTtsEncoder(sample_rate=16000, channels=1, frame_ms=20, packets_per_message=2)
    messages = enc.encode(pcm_in) + enc.flush()
    assert enc.packets_encoded == 3
    decoder = OpusMicDecoder(sample_rate=16000, channels=1)
    pcm_out = b"".join(decoder.feed(ad) for ad in messages)
    assert decoder.packets_decoded == 3
    # Each 20 ms frame decodes back to 320 samples * 2 bytes; three frames.
    assert len(pcm_out) == 3 * frame_samples * 2
