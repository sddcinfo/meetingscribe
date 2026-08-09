"""GO-key / temple-touchpad decoders + normalizer (Phase 2 button work).

The decoders live in ``sovereignsight_hub.go_key`` (not the vendored driver, to
avoid the dev-box sibling shadowing it). Frames are built with the driver's own
protobuf Writer + framing so the decoders run against byte-exact carrier
envelopes, then the normalizer is driven with an injected fake clock so the 0.6s
mirror window is deterministic.
"""

from __future__ import annotations

import pytest

pytest.importorskip("inmo_go3")

from inmo_go3.core import enums as E
from inmo_go3.core.framing import build_frame, parse_frame
from inmo_go3.core.protobuf import Writer
from sovereignsight_hub.go_key import (
    GoGesture,
    GoKeyNormalizer,
    Observation,
    SoundEventType,
    SoundTriggerField,
    TouchActionType,
    TpCommandField,
    classify_go_key,
    parse_ring_gesture,
    parse_sound_trigger,
    parse_touch_gesture,
)


def _envelope(msg_type: E.MessageType, carrier_field: int, submessage: bytes) -> bytes:
    return (
        Writer()
        .varint(int(E.EnvelopeField.MSG_TYPE), int(msg_type))
        .message(carrier_field, submessage)
        .to_bytes()
    )


def _sound_payload(event: int) -> bytes:
    inner = Writer().varint(int(SoundTriggerField.EVENT), event).to_bytes()
    return _envelope(E.MessageType.SOUND_EVENT, int(E.EnvelopeField.SOUND_TRIGGER), inner)


def _touch_payload(action: int | None) -> bytes:
    inner = Writer()
    if action is not None:
        inner.varint(int(TpCommandField.ACTION_GESTURE), action)
    return _envelope(E.MessageType.INTERACTION_EVENTS, int(E.EnvelopeField.TOUCH), inner.to_bytes())


def _ring_payload(key_code: int) -> bytes:
    key_report = Writer().varint(int(E.RingKeyReportField.KEY_CODE), key_code).to_bytes()
    ble = (
        Writer()
        .varint(int(E.BleCentralField.MSG_TYPE), int(E.BleCentralMessageType.RING_KEY_RRT))
        .message(int(E.BleCentralField.KEY_REPORT), key_report)
        .to_bytes()
    )
    return _envelope(E.MessageType.BLE_CENTRAL, int(E.EnvelopeField.BLE_CENTRAL), ble)


def _frame(payload: bytes, *, total_packets: int = 1) -> bytes:
    return build_frame(payload, 1, total_packets=total_packets, current_packet=0)


class _FakeClock:
    """A monotonic-style clock the test advances by hand (no real time)."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


# ── Per-carrier decoders ──────────────────────────────────────────────────────


def test_sound_trigger_decodes_click_and_long():
    assert parse_sound_trigger(_sound_payload(int(SoundEventType.SINGLE_CLICK))) == GoGesture.CLICK
    assert (
        parse_sound_trigger(_sound_payload(int(SoundEventType.LONG_PRESS))) == GoGesture.LONG_PRESS
    )


def test_ring_decodes_click_and_long():
    assert parse_ring_gesture(_ring_payload(int(E.RingKeyCode.GO_CLICK))) == GoGesture.CLICK
    assert (
        parse_ring_gesture(_ring_payload(int(E.RingKeyCode.GO_LONG_PRESS))) == GoGesture.LONG_PRESS
    )


def test_ring_surfaces_touch_slides_as_prev_next():
    assert (
        parse_ring_gesture(_ring_payload(int(E.RingKeyCode.TOUCH_SLIDE_LEFT)))
        == GoGesture.RING_PREV
    )
    assert (
        parse_ring_gesture(_ring_payload(int(E.RingKeyCode.TOUCH_SLIDE_RIGHT)))
        == GoGesture.RING_NEXT
    )


def test_touch_decodes_double_triple_and_swipes():
    cases = {
        int(TouchActionType.TOUCH_DOUBLE_CLICK): GoGesture.DOUBLE_CLICK,
        int(TouchActionType.TOUCH_TRIPLE): GoGesture.TRIPLE,
        int(TouchActionType.SWIPE_X_ADD): GoGesture.SWIPE_FWD,
        int(TouchActionType.SWIPE_X_MINUS): GoGesture.SWIPE_BACK,
        int(TouchActionType.SWIPE_Y_ADD): GoGesture.SWIPE_UP,
        int(TouchActionType.SWIPE_Y_MINUS): GoGesture.SWIPE_DOWN,
        int(TouchActionType.PRESS_AND_HOLD): GoGesture.LONG_PRESS,
    }
    for action, expected in cases.items():
        assert parse_touch_gesture(_touch_payload(action)) == expected


def test_touch_single_click_is_none_because_proto3_default_is_omitted():
    # TOUCH_SINGLE_CLICK=0 is the proto3 default, so the action_gesture field is
    # never written: a temple single click is invisible on this carrier (the GO
    # single click still arrives on the sound and ring carriers). An explicit 0
    # is equally unactionable.
    assert parse_touch_gesture(_touch_payload(None)) is None
    assert parse_touch_gesture(_touch_payload(0)) is None


def test_decoders_ignore_other_carriers():
    # Each carrier is a distinct envelope field, so a decoder must stay silent on
    # another carrier's envelope (no field-number collision).
    assert parse_sound_trigger(_ring_payload(int(E.RingKeyCode.GO_CLICK))) is None
    assert parse_touch_gesture(_sound_payload(int(SoundEventType.SINGLE_CLICK))) is None
    assert parse_ring_gesture(_touch_payload(int(TouchActionType.TOUCH_DOUBLE_CLICK))) is None


# ── classify_go_key ───────────────────────────────────────────────────────────


def test_classify_one_press_on_three_carriers_returns_three_ordered_observations():
    # LONG_PRESS is the one gesture all three carriers surface (a single click is
    # omitted on the touch carrier), so it exercises the full mirror trio.
    frames = [
        parse_frame(_frame(_sound_payload(int(SoundEventType.LONG_PRESS)))),
        parse_frame(_frame(_ring_payload(int(E.RingKeyCode.GO_LONG_PRESS)))),
        parse_frame(_frame(_touch_payload(int(TouchActionType.PRESS_AND_HOLD)))),
    ]
    observations = classify_go_key(frames)
    assert [o.carrier for o in observations] == ["sound", "ring", "touch"]
    assert all(o.gesture == GoGesture.LONG_PRESS for o in observations)
    assert [o.seq for o in observations] == [0, 1, 2]


def test_classify_two_distinct_actions_returns_both():
    frames = [
        parse_frame(_frame(_sound_payload(int(SoundEventType.SINGLE_CLICK)))),
        parse_frame(_frame(_touch_payload(int(TouchActionType.SWIPE_Y_ADD)))),
    ]
    observations = classify_go_key(frames)
    assert [(o.carrier, o.gesture) for o in observations] == [
        ("sound", GoGesture.CLICK),
        ("touch", GoGesture.SWIPE_UP),
    ]


def test_classify_skips_fragmented_and_crc_bad_frames():
    good = _frame(_sound_payload(int(SoundEventType.SINGLE_CLICK)))
    fragmented = _frame(_ring_payload(int(E.RingKeyCode.GO_CLICK)), total_packets=2)
    corrupt = bytearray(_frame(_touch_payload(int(TouchActionType.TOUCH_DOUBLE_CLICK))))
    corrupt[2] ^= 0xFF  # flip a header byte so the trailing CRC no longer matches

    observations = classify_go_key(
        [parse_frame(good), parse_frame(bytes(fragmented)), parse_frame(bytes(corrupt))]
    )
    assert len(observations) == 1
    assert observations[0].carrier == "sound"


def test_classify_accepts_raw_frame_bytes_and_a_single_blob():
    click = _frame(_sound_payload(int(SoundEventType.SINGLE_CLICK)))
    swipe = _frame(_touch_payload(int(TouchActionType.SWIPE_Y_MINUS)))

    from_list = classify_go_key([click, swipe])
    from_blob = classify_go_key(click + swipe)

    expected = [GoGesture.CLICK, GoGesture.SWIPE_DOWN]
    assert [o.gesture for o in from_list] == expected
    assert [o.gesture for o in from_blob] == expected


# ── GoKeyNormalizer ───────────────────────────────────────────────────────────


def test_normalizer_collapses_a_mirror_trio_to_one_gesture():
    clock = _FakeClock()
    norm = GoKeyNormalizer(clock=clock)
    trio = [
        Observation("sound", GoGesture.LONG_PRESS, 0),
        Observation("ring", GoGesture.LONG_PRESS, 1),
        Observation("touch", GoGesture.LONG_PRESS, 2),
    ]
    assert norm.feed(trio) == [GoGesture.LONG_PRESS]


def test_normalizer_two_presses_past_the_window_emit_twice():
    clock = _FakeClock()
    norm = GoKeyNormalizer(clock=clock)
    assert norm.feed([Observation("sound", GoGesture.CLICK, 0)]) == [GoGesture.CLICK]
    clock.advance(1.0)  # beyond the 0.6s mirror window: a new physical press
    assert norm.feed([Observation("sound", GoGesture.CLICK, 0)]) == [GoGesture.CLICK]


def test_normalizer_swipe_and_click_in_one_feed_both_emit():
    clock = _FakeClock()
    norm = GoKeyNormalizer(clock=clock)
    batch = [
        Observation("touch", GoGesture.SWIPE_UP, 0),
        Observation("sound", GoGesture.CLICK, 1),
        Observation("ring", GoGesture.CLICK, 2),  # mirrors the sound click
    ]
    assert norm.feed(batch) == [GoGesture.SWIPE_UP, GoGesture.CLICK]


def test_normalizer_same_carrier_repeat_is_a_second_press_not_a_mirror():
    clock = _FakeClock()
    norm = GoKeyNormalizer(clock=clock)
    batch = [
        Observation("sound", GoGesture.CLICK, 0),
        Observation("ring", GoGesture.CLICK, 1),  # mirror of press 1
        Observation("sound", GoGesture.CLICK, 2),  # press 2: sound fired again
        Observation("ring", GoGesture.CLICK, 3),  # mirror of press 2
    ]
    assert norm.feed(batch) == [GoGesture.CLICK, GoGesture.CLICK]


def test_normalizer_dedups_a_mirror_that_straddles_two_feeds():
    clock = _FakeClock()
    norm = GoKeyNormalizer(clock=clock)
    assert norm.feed([Observation("sound", GoGesture.LONG_PRESS, 0)]) == [GoGesture.LONG_PRESS]
    clock.advance(0.1)  # still inside the window
    assert norm.feed([Observation("ring", GoGesture.LONG_PRESS, 0)]) == []
