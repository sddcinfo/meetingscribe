"""A tiny protobuf wire-format writer/reader.

The companion app's messages are protobuf (MessageProto.Message envelope). We
build them by hand rather than pulling in the protobuf runtime, both to stay
dependency-light and because the wire form is trivial: every field we emit is a
varint, a length-delimited bytes/string, or a fixed float/double. Field order
matches the decompiled builders so payloads are byte-identical to the app.

Wire types: 0 = varint, 1 = 64-bit, 2 = length-delimited, 5 = 32-bit.
"""

from __future__ import annotations

import struct

WIRE_VARINT = 0
WIRE_I64 = 1
WIRE_LEN = 2
WIRE_I32 = 5


def encode_varint(value: int) -> bytes:
    """Encode an unsigned base-128 varint."""
    if value < 0:
        # Protobuf encodes a negative int32/int64 as a 10-byte varint (two's
        # complement in 64 bits). None of the ported builders emit negatives,
        # but handle it so a caller cannot silently produce a short varint.
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def tag(field: int, wire: int) -> bytes:
    return encode_varint((field << 3) | wire)


def field_varint(field: int, value: int) -> bytes:
    return tag(field, WIRE_VARINT) + encode_varint(value)


def field_bool(field: int, value: bool) -> bytes:
    return field_varint(field, 1 if value else 0)


def field_bytes(field: int, value: bytes) -> bytes:
    return tag(field, WIRE_LEN) + encode_varint(len(value)) + value


def field_string(field: int, value: str) -> bytes:
    return field_bytes(field, value.encode("utf-8"))


def field_message(field: int, value: bytes) -> bytes:
    """A nested message is just length-delimited bytes on the wire."""
    return field_bytes(field, value)


def field_float(field: int, value: float) -> bytes:
    return tag(field, WIRE_I32) + struct.pack("<f", value)


def field_double(field: int, value: float) -> bytes:
    return tag(field, WIRE_I64) + struct.pack("<d", value)


class Writer:
    """Accumulates fields in insertion order and emits the concatenated bytes."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def varint(self, field: int, value: int) -> Writer:
        self._buf += field_varint(field, value)
        return self

    def bool(self, field: int, value: bool) -> Writer:
        self._buf += field_bool(field, value)
        return self

    def string(self, field: int, value: str) -> Writer:
        self._buf += field_string(field, value)
        return self

    def bytes(self, field: int, value: bytes) -> Writer:
        self._buf += field_bytes(field, value)
        return self

    def message(self, field: int, value: bytes) -> Writer:
        self._buf += field_message(field, value)
        return self

    def float(self, field: int, value: float) -> Writer:
        self._buf += field_float(field, value)
        return self

    def double(self, field: int, value: float) -> Writer:
        self._buf += field_double(field, value)
        return self

    def raw(self, data: bytes) -> Writer:
        self._buf += data
        return self

    def to_bytes(self) -> bytes:
        return bytes(self._buf)


def decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    """Return (value, next_pos) for the varint starting at buf[pos]."""
    result = 0
    shift = 0
    while True:
        b = buf[pos]
        result |= (b & 0x7F) << shift
        pos += 1
        if not b & 0x80:
            return result, pos
        shift += 7


def parse_fields(buf: bytes) -> list[tuple[int, int, object]]:
    """Shallow-parse a protobuf message into (field, wire, value) tuples.

    Length-delimited values are returned as raw bytes; varints as ints; fixed
    widths as their packed bytes. Enough to introspect replies without schemas.
    """
    out: list[tuple[int, int, object]] = []
    pos = 0
    n = len(buf)
    while pos < n:
        key, pos = decode_varint(buf, pos)
        field, wire = key >> 3, key & 0x07
        if wire == WIRE_VARINT:
            val, pos = decode_varint(buf, pos)
            out.append((field, wire, val))
        elif wire == WIRE_LEN:
            length, pos = decode_varint(buf, pos)
            out.append((field, wire, buf[pos : pos + length]))
            pos += length
        elif wire == WIRE_I64:
            out.append((field, wire, buf[pos : pos + 8]))
            pos += 8
        elif wire == WIRE_I32:
            out.append((field, wire, buf[pos : pos + 4]))
            pos += 4
        else:
            raise ValueError(f"unsupported wire type {wire}")
    return out
