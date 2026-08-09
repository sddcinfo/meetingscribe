"""Linear resampler + the offline fake TTS source.

The meeting-scribe HTTP source is a service path (httpx, network) and is not
exercised here; the fake source and the resampler are pure and hermetic.
"""

from __future__ import annotations

import array

import pytest

from sovereignsight_hub.opus_decode import parse_audiodata
from sovereignsight_hub.opus_encode import OpusTtsEncoder, null_encoder
from sovereignsight_hub.tts_source import FakeTtsSource, LinearResampler


def _samples(pcm: bytes) -> array.array:
    a = array.array("h")
    a.frombytes(pcm)
    return a


def test_resampler_passthrough_same_rate():
    r = LinearResampler(16000, 16000)
    pcm = b"\x01\x02\x03\x04"
    assert r.process(pcm) == pcm
    assert r.flush() == b""


def test_resampler_downsamples_24k_to_16k_length():
    r = LinearResampler(24000, 16000)
    src = array.array("h", [i % 100 for i in range(2400)])  # 100 ms @ 24 kHz
    out = r.process(src.tobytes()) + r.flush()
    got = len(_samples(out))
    # 24k -> 16k is a 2/3 ratio: ~1600 output samples, within a couple of samples.
    assert abs(got - 1600) <= 3


def test_resampler_chunked_matches_single_shot_count():
    src = array.array("h", [(i * 7) % 200 - 100 for i in range(3000)])
    one = LinearResampler(24000, 16000)
    single = one.process(src.tobytes()) + one.flush()
    chunked = LinearResampler(24000, 16000)
    out = bytearray()
    # Feed in awkward, non-frame-aligned chunks (even byte counts).
    view = src.tobytes()
    for i in range(0, len(view), 314 * 2):
        out += chunked.process(view[i : i + 314 * 2])
    out += chunked.flush()
    assert abs(len(_samples(bytes(out))) - len(_samples(single))) <= 1


def test_resampler_rejects_odd_length():
    with pytest.raises(ValueError):
        LinearResampler(24000, 16000).process(b"\x00\x00\x00")


def test_fake_tts_source_yields_pcm_sized_to_text():
    src = FakeTtsSource(sample_rate=16000, ms_per_char=60, min_ms=200, chunk_ms=20)
    chunks = list(src.synthesize("hello"))
    assert len(chunks) > 1  # streamed in 20 ms pieces
    total = b"".join(chunks)
    assert all(len(c) % 2 == 0 for c in chunks)  # whole s16le samples
    # 5 chars * 60 ms = 300 ms @ 16 kHz = 4800 samples * 2 bytes.
    assert len(total) == 4800 * 2


def test_fake_tts_empty_text_still_emits_minimum():
    src = FakeTtsSource(sample_rate=16000, min_ms=200, chunk_ms=20)
    total = b"".join(src.synthesize(""))
    assert len(total) == int(16000 * 0.200) * 2


def test_fake_tts_feeds_encoder_end_to_end():
    src = FakeTtsSource(sample_rate=16000, ms_per_char=60, chunk_ms=20)
    enc = OpusTtsEncoder(
        sample_rate=16000, frame_ms=20, packets_per_message=3, packet_encoder=null_encoder(16000, 1)
    )
    messages: list[bytes] = []
    for pcm in src.synthesize("test"):
        messages += enc.encode(pcm)
    messages += enc.flush()
    assert messages
    # Everything the encoder emits parses on the decode side.
    decoder_view = [parse_audiodata(ad).packets() for ad in messages]
    assert all(pkts for pkts in decoder_view)
    # A non-libopus null encoder cannot be decoded to PCM, but the count is known.
    assert enc.packets_encoded == sum(len(p) for p in decoder_view)


def test_null_encoder_packets_are_frame_split_exact():
    enc = OpusTtsEncoder(
        sample_rate=16000, frame_ms=20, packets_per_message=2, packet_encoder=null_encoder(16000, 1)
    )
    messages = enc.encode(b"\x03" * (640 * 4)) + enc.flush()
    for ad in messages:
        msg = parse_audiodata(ad)
        # frame_lengths must sum to opus_data length (no fallback path taken).
        assert sum(msg.frame_lengths) == len(msg.opus_data)
