"""Speaker routing + the offline fake audio-out sink.

The Inmo sink is a hardware path (BlueZ, ch5) and is not exercised here; the
routing map and the fake sink's envelope wrap are pure and hermetic.
"""

from __future__ import annotations

import pytest

from sovereignsight_hub.audio_out import (
    FakeAudioOutSink,
    SpeakerRoute,
    parse_route,
    route_for_direction,
)
from sovereignsight_hub.audio_source import extract_audiodata
from sovereignsight_hub.opus_encode import build_audiodata


def test_direction_maps_to_route():
    # Self (your reply) broadcasts to the other party; their line plays in your ear.
    assert route_for_direction("self") is SpeakerRoute.EXTERNAL
    assert route_for_direction("other") is SpeakerRoute.INTERNAL


def test_direction_invalid_rejected():
    with pytest.raises(ValueError):
        route_for_direction("sideways")


def test_parse_route_names():
    assert parse_route("internal") is SpeakerRoute.INTERNAL
    assert parse_route("external") is SpeakerRoute.EXTERNAL
    with pytest.raises(ValueError):
        parse_route("loud")


def test_route_self_sound_mapping():
    # Hypothesis 1: broadcast-other lines up with TranslateSelfSound.YES(1).
    assert SpeakerRoute.EXTERNAL.translate_self_sound == 1
    assert SpeakerRoute.INTERNAL.translate_self_sound == 0


def test_route_target_description_distinct():
    assert "external" in SpeakerRoute.EXTERNAL.target_description.lower()
    assert "wearer" in SpeakerRoute.INTERNAL.target_description.lower()


def test_fake_sink_records_and_wraps():
    sink = FakeAudioOutSink(route=SpeakerRoute.EXTERNAL)
    sink.open()
    ad = build_audiodata([b"AAAA", b"BB"], sample_rate=16000, channels=1)
    sink.send(ad)
    sink.close()
    assert sink.messages_sent == 1
    assert sink.bytes_sent == len(sink.sent[0])
    # The recorded frame is the AUDIO envelope; unwrapping recovers the AudioData.
    assert extract_audiodata(sink.sent[0]) == ad
