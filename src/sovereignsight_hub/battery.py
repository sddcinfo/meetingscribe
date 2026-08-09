"""Glasses + ring battery-percent decoding for the inbound aa55 ch5 stream.

Lives in the hub, not the vendored ``inmo_go3`` driver, for the same reason as
``go_key.py``: this is meeting-scribe's interpretation of two proto carriers
that the driver exposes only as raw fields, and the hub package has no sibling
editable install to shadow it on a dev box, whereas ``inmo_go3`` does.

Two carriers, proven byte-exact against a captured glasses session:

- GLASSES battery: msg_type ``GLASSES_STATE`` (20), carried in envelope field
  23 (``DEVICE_STATUS``). The submessage's field 8 holds a nested percent
  submessage (field 1 = the 0-100 value). Neither the outer field-8 slot nor
  its inner percent field has a driver enum yet (only this one path is
  proven), so both are named locally rather than added to the shadowed
  driver.
- RING battery: msg_type ``RING_SETTINGS`` (22), carried in envelope field 25
  (``RING_SETTINGS``). The submessage's ``MSG_TYPE`` field selects
  ``RING_BAT_LEVEL``, whose payload (field ``RING_BAT_LEVEL``) is a nested
  {mac (17-char string), percent} pair. The outer field numbers already have
  driver enums (``RingSettingsField``/``RingSettingsMessageType``); the inner
  mac/percent layout happens to match the driver's ``RingBatteryReportField``
  (used elsewhere for a different carrier, BleCentral), but this is a distinct
  proto path, so its field numbers are named locally rather than reused.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from inmo_go3.core import enums as E
from inmo_go3.core.framing import Frame, iter_frames, parse_frame
from inmo_go3.core.protobuf import parse_fields

# A batch as received: Frame objects, raw per-frame bytes, or one byte blob to
# split on the aa55 magic. Mirrors go_key.FrameBatch.
FrameBatch = Iterable["Frame | bytes | bytearray"] | bytes | bytearray

# DeviceStatus's battery submessage, riding envelope field 23 under msg_type
# GLASSES_STATE(20). Not in the driver's enums (see module docstring).
_DEVICE_STATUS_BATTERY_FIELD = 8
_DEVICE_STATUS_BATTERY_PCT_FIELD = 1

# RingSettings' battery-level submessage, riding envelope field 25 under
# msg_type RING_SETTINGS(22). The mac/pct field numbers inside it (see module
# docstring for why they are not the driver's RingBatteryReportField).
_RING_BATTERY_MAC_FIELD = 1
_RING_BATTERY_PCT_FIELD = 2
_RING_MAC_LEN = len("xx:xx:xx:xx:xx:xx")


@dataclass(frozen=True)
class BatteryReading:
    """One decoded battery update. The glasses and ring report on separate
    carriers, so a single inbound batch normally decodes only one side; any
    subset of fields may be populated."""

    glasses_pct: int | None = None
    ring_pct: int | None = None
    ring_mac: str | None = None

    def is_empty(self) -> bool:
        return self.glasses_pct is None and self.ring_pct is None and self.ring_mac is None


def _safe_parse_fields(buf: bytes) -> list[tuple[int, int, object]]:
    """``parse_fields``, tolerant of a truncated buffer.

    ``parse_fields`` indexes past the end of ``buf`` on a varint whose
    continuation bit is set on the final byte (a short/malformed payload), so a
    frame with a corrupt tail must not crash the decoder: this is the one
    boundary where an untrusted device payload meets a driver parser that
    trusts its input, so it is guarded here rather than upstream.
    """
    try:
        return parse_fields(buf)
    except IndexError:
        return []


def _first_field(fields: list[tuple[int, int, object]], field_no: int) -> object:
    for f, _wire, value in fields:
        if f == field_no:
            return value
    return None


def _valid_pct(value: object) -> int | None:
    """A decoded battery percent must be a plausible 0..100 int, else reject."""
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    if value < 0 or value > 100:
        return None
    return value


def parse_glasses_battery(payload: bytes) -> int | None:
    """Decode a GLASSES_STATE envelope's battery submessage into a percent.

    None when the envelope is not GLASSES_STATE, carries no DEVICE_STATUS
    field, or the nested percent is missing/out of range. Never raises: a
    short or malformed payload just fails to find the fields it looks for.
    """
    fields = _safe_parse_fields(payload)
    if _first_field(fields, int(E.EnvelopeField.MSG_TYPE)) != int(E.MessageType.GLASSES_STATE):
        return None
    sub = _first_field(fields, int(E.EnvelopeField.DEVICE_STATUS))
    if not isinstance(sub, (bytes, bytearray)):
        return None
    battery = _first_field(_safe_parse_fields(bytes(sub)), _DEVICE_STATUS_BATTERY_FIELD)
    if not isinstance(battery, (bytes, bytearray)):
        return None
    pct = _first_field(_safe_parse_fields(bytes(battery)), _DEVICE_STATUS_BATTERY_PCT_FIELD)
    return _valid_pct(pct)


def parse_ring_battery(payload: bytes) -> tuple[int, str] | None:
    """Decode a RING_SETTINGS envelope's battery-level submessage into (pct, mac).

    None when the envelope is not RING_SETTINGS, its inner MSG_TYPE is not
    RING_BAT_LEVEL, or the mac/percent pair is missing/malformed. Never raises.
    """
    fields = _safe_parse_fields(payload)
    if _first_field(fields, int(E.EnvelopeField.MSG_TYPE)) != int(E.MessageType.RING_SETTINGS):
        return None
    sub = _first_field(fields, int(E.EnvelopeField.RING_SETTINGS))
    if not isinstance(sub, (bytes, bytearray)):
        return None
    sub_fields = _safe_parse_fields(bytes(sub))
    msg_type = _first_field(sub_fields, int(E.RingSettingsField.MSG_TYPE))
    if msg_type != int(E.RingSettingsMessageType.RING_BAT_LEVEL):
        return None
    level_sub = _first_field(sub_fields, int(E.RingSettingsField.RING_BAT_LEVEL))
    if not isinstance(level_sub, (bytes, bytearray)):
        return None
    level_fields = _safe_parse_fields(bytes(level_sub))
    mac_raw = _first_field(level_fields, _RING_BATTERY_MAC_FIELD)
    pct = _valid_pct(_first_field(level_fields, _RING_BATTERY_PCT_FIELD))
    if pct is None or not isinstance(mac_raw, (bytes, bytearray)):
        return None
    mac = bytes(mac_raw).decode("utf-8", "replace")
    if len(mac) != _RING_MAC_LEN:
        return None
    return pct, mac


def _decode_one(payload: bytes) -> BatteryReading | None:
    glasses_pct = parse_glasses_battery(payload)
    if glasses_pct is not None:
        return BatteryReading(glasses_pct=glasses_pct)
    ring = parse_ring_battery(payload)
    if ring is not None:
        pct, mac = ring
        return BatteryReading(ring_pct=pct, ring_mac=mac)
    return None


def _iter_batch(frames: FrameBatch) -> Iterator[Frame]:
    """Yield Frame objects from a batch of Frames, raw frame bytes, or one blob."""
    if isinstance(frames, (bytes, bytearray)):
        yield from iter_frames(bytes(frames))
        return
    for item in frames:
        if isinstance(item, Frame):
            yield item
        elif isinstance(item, (bytes, bytearray)):
            try:
                yield parse_frame(bytes(item))
            except ValueError:
                continue


def decode_battery(frames: FrameBatch) -> BatteryReading | None:
    """Decode battery telemetry from a batch of inbound ch5 frames.

    Only single-fragment, CRC-ok frames are considered (mirrors
    ``classify_go_key``'s frame gating): a fragmented or corrupt frame cannot
    be trusted. The glasses and ring land on separate carriers/frames, so a
    batch that happens to carry both merges into one reading; the last frame
    of each kind wins (a batch normally holds at most one of each). None when
    nothing in the batch decodes.
    """
    glasses_pct: int | None = None
    ring_pct: int | None = None
    ring_mac: str | None = None
    for frame in _iter_batch(frames):
        if frame.total_packets != 1 or not frame.crc_ok:
            continue
        reading = _decode_one(frame.payload)
        if reading is None:
            continue
        if reading.glasses_pct is not None:
            glasses_pct = reading.glasses_pct
        if reading.ring_pct is not None:
            ring_pct = reading.ring_pct
            ring_mac = reading.ring_mac
    if glasses_pct is None and ring_pct is None:
        return None
    return BatteryReading(glasses_pct=glasses_pct, ring_pct=ring_pct, ring_mac=ring_mac)
