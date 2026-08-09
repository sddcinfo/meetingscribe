"""AudioData parse + frameLength split + OpusMicDecoder, with a fake decoder.

These are the DECOMPILE-derived framing assumptions the hardware step validates;
here we lock the byte-splitting logic so a regression is caught offline.
"""

from __future__ import annotations

import pytest
from pb_helpers import build_audiodata, pb_len

from sovereignsight_hub.opus_decode import OpusMicDecoder, parse_audiodata


def test_parse_header_and_split():
    packets = [b"AAAA", b"BB", b"CCCCCC"]
    msg = parse_audiodata(build_audiodata(packets))
    assert msg.sample_rate == 16000
    assert msg.channels == 1
    assert msg.frame_lengths == [4, 2, 6]
    assert msg.packets() == packets


def test_single_packet_without_framelength():
    msg = parse_audiodata(build_audiodata([b"XYZ"], with_framelength=False))
    assert msg.frame_lengths == []
    assert msg.packets() == [b"XYZ"]


def test_split_fallback_on_mismatch():
    # frameLength claims 3+3 but opusData is 5 bytes -> treat as one packet.
    payload = build_audiodata([b"ABCDE"], frame_lengths=[3, 3])
    msg = parse_audiodata(payload)
    assert msg.packets() == [b"ABCDE"]


def test_empty_opusdata_yields_no_packets():
    # An opusData-less AudioData (just a header) yields nothing to decode.
    header_only = pb_len(1, b"")
    assert parse_audiodata(header_only).packets() == []


def test_decoder_feed_concatenates_pcm():
    packets = [b"aa", b"bbb"]  # 2 + 3 input bytes
    # Fake per-packet decoder: 2 PCM bytes per input byte.
    decoder = OpusMicDecoder(packet_decoder=lambda p: b"\x00\x00" * len(p))
    pcm = decoder.feed(build_audiodata(packets))
    assert len(pcm) == 2 * (2 + 3)
    assert decoder.packets_decoded == 2
    assert decoder.decode_errors == 0


def test_decoder_skips_bad_packet_and_continues():
    def flaky(packet: bytes) -> bytes:
        if packet == b"boom":
            raise ValueError("bad frame")
        return b"\x11\x11"

    decoder = OpusMicDecoder(packet_decoder=flaky)
    decoder.feed(build_audiodata([b"ok", b"boom", b"ok"]))
    assert decoder.decode_errors == 1
    assert decoder.packets_decoded == 2


def test_opuslib_roundtrip():
    """Real libopus encode -> AudioData -> decode, when opuslib is installed."""
    opuslib = pytest.importorskip("opuslib")
    try:
        encoder = opuslib.Encoder(16000, 1, "voip")
    except Exception as exc:  # pragma: no cover - missing system libopus
        pytest.skip(f"libopus unavailable: {exc}")
    frame_samples = 320  # 20 ms at 16 kHz
    pcm_in = b"\x10\x00" * frame_samples
    packet = encoder.encode(pcm_in, frame_samples)
    payload = build_audiodata([packet, packet])
    decoder = OpusMicDecoder(sample_rate=16000, channels=1)
    pcm_out = decoder.feed(payload)
    assert decoder.packets_decoded == 2
    # Each 20 ms frame decodes back to 320 samples * 2 bytes; two frames.
    assert len(pcm_out) == 2 * frame_samples * 2
