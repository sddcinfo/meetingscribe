"""Glasses + ring battery decoding, against hex captured on real hardware.

Both payloads below are byte-exact captures (see battery.py's module docstring
for the field-by-field breakdown): a GLASSES_STATE envelope reporting 100% and
a RING_SETTINGS envelope reporting the ring at 100% with its MAC.
"""

from __future__ import annotations

import pytest

pytest.importorskip("inmo_go3")

from inmo_go3.core.framing import build_frame
from inmo_go3.core.protobuf import Writer
from sovereignsight_hub.battery import (
    BatteryReading,
    decode_battery,
    parse_glasses_battery,
    parse_ring_battery,
)

# Captured on hardware: GLASSES_STATE(20), field23(DEVICE_STATUS) ->
# field8 -> field1 = 100.
_GLASSES_HEX = "1014ba0106080742020864"
# Captured on hardware: RING_SETTINGS(22), field25(RING_SETTINGS) ->
# field1=4(RING_BAT_LEVEL) -> field5 = {mac="0c:86:29:c9:16:f5", pct=100}.
_RING_HEX = "08011016ca011908042a150a1130633a38363a32393a63393a31363a66351064"


def _frame(payload: bytes) -> bytes:
    return build_frame(payload, 1, total_packets=1, current_packet=0)


def test_parse_glasses_battery_decodes_the_captured_payload():
    assert parse_glasses_battery(bytes.fromhex(_GLASSES_HEX)) == 100


def test_parse_ring_battery_decodes_the_captured_payload():
    assert parse_ring_battery(bytes.fromhex(_RING_HEX)) == (100, "0c:86:29:c9:16:f5")


def test_decode_battery_glasses_frame():
    reading = decode_battery([_frame(bytes.fromhex(_GLASSES_HEX))])
    assert reading == BatteryReading(glasses_pct=100, ring_pct=None, ring_mac=None)


def test_decode_battery_ring_frame():
    reading = decode_battery([_frame(bytes.fromhex(_RING_HEX))])
    assert reading == BatteryReading(glasses_pct=None, ring_pct=100, ring_mac="0c:86:29:c9:16:f5")


def test_decode_battery_merges_both_carriers_in_one_batch():
    frames = [_frame(bytes.fromhex(_GLASSES_HEX)), _frame(bytes.fromhex(_RING_HEX))]
    reading = decode_battery(frames)
    assert reading == BatteryReading(glasses_pct=100, ring_pct=100, ring_mac="0c:86:29:c9:16:f5")


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\x10",  # a lone continuation-bit varint byte: truncated mid-field
        bytes.fromhex("1014ba01"),  # DEVICE_STATUS tag with no length/body
    ],
)
def test_malformed_or_short_payload_yields_none_and_does_not_raise(payload):
    assert parse_glasses_battery(payload) is None
    assert parse_ring_battery(payload) is None
    assert decode_battery([_frame(payload)]) is None


def test_percent_over_100_is_rejected():
    inner_pct = Writer().varint(1, 150).to_bytes()
    field8 = Writer().message(8, inner_pct).to_bytes()
    device_status = Writer().message(23, field8).to_bytes()  # EnvelopeField.DEVICE_STATUS
    envelope = Writer().varint(2, 20).raw(device_status).to_bytes()  # MSG_TYPE, GLASSES_STATE
    assert parse_glasses_battery(envelope) is None
    assert decode_battery([_frame(envelope)]) is None


def test_non_battery_msg_type_yields_nothing():
    # INTERACTION_EVENTS(7): a real, but non-battery, message type.
    envelope = Writer().varint(2, 7).to_bytes()
    assert parse_glasses_battery(envelope) is None
    assert parse_ring_battery(envelope) is None
    assert decode_battery([_frame(envelope)]) is None


def test_fragmented_or_crc_bad_frames_are_ignored():
    payload = bytes.fromhex(_GLASSES_HEX)
    fragmented = build_frame(payload, 1, total_packets=2, current_packet=0)
    assert decode_battery([fragmented]) is None

    good = bytearray(_frame(payload))
    good[-1] ^= 0xFF  # corrupt the trailing CRC byte
    assert decode_battery([bytes(good)]) is None


def test_battery_reading_is_empty():
    assert BatteryReading().is_empty()
    assert not BatteryReading(glasses_pct=1).is_empty()
