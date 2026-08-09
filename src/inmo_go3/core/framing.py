"""INMO GO3 transport frame + CRC-16/CCITT-FALSE.

Verified byte-exact against captured heartbeats (see tests/test_framing.py and
the original validate_crc.py). Do not change the field order or CRC parameters:
the glasses reject a frame whose CRC does not match.

Frame layout (all big-endian), per BluetoothPacketAssembler.createPacket:

    off size field
    0   2    magic          = AA 55
    2   2    packetId       increments per message
    4   2    totalPackets   fragment count
    6   2    currentPacket  fragment index (0-based)
    8   1    src            0x03 = PHONE
    9   1    dst            0x01 = CHIP_337 (W337); 0x02 = CHIP_7036
    10  2    payloadLen     bytes of payload in this fragment
    12  N    payload        message bytes
    12+N 2   crc16          CRC-16/CCITT-FALSE over bytes [0 .. 12+N-1]
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

MAGIC = b"\xaa\x55"
HEADER_LEN = 12  # magic(2) + ids(6) + src(1) + dst(1) + payloadLen(2)
CRC_LEN = 2
FIXED_LEN = HEADER_LEN + CRC_LEN  # 14 bytes of overhead per fragment

# Endpoint identifiers used in the src/dst fields.
SRC_PHONE = 0x03
DST_W337 = 0x01  # UNISOC W337, the control chip; the default control target
DST_7036 = 0x02  # Bluetrum BT-audio SoC

# Default link MTU. Max payload per fragment is MTU minus the fixed overhead.
DEFAULT_MTU = 244
MAX_PAYLOAD = DEFAULT_MTU - FIXED_LEN


def crc16_ccitt_false(data: bytes) -> int:
    """CRC-16/CCITT-FALSE: init 0xFFFF, poly 0x1021, no reflect, no final xor."""
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc & 0xFFFF


def build_frame(
    payload: bytes,
    packet_id: int,
    *,
    total_packets: int = 1,
    current_packet: int = 0,
    src: int = SRC_PHONE,
    dst: int = DST_W337,
) -> bytes:
    """Wrap one payload fragment in the aa55 frame with a trailing CRC."""
    head = MAGIC + struct.pack(
        ">HHH", packet_id & 0xFFFF, total_packets & 0xFFFF, current_packet & 0xFFFF
    )
    head += bytes((src & 0xFF, dst & 0xFF)) + struct.pack(">H", len(payload))
    body = head + payload
    return body + struct.pack(">H", crc16_ccitt_false(body))


def build_frames(
    payload: bytes,
    packet_id: int,
    *,
    mtu: int = DEFAULT_MTU,
    src: int = SRC_PHONE,
    dst: int = DST_W337,
) -> list[bytes]:
    """Fragment a payload across as many frames as the MTU requires.

    Every fragment shares one packetId and carries its own totalPackets /
    currentPacket. A payload that fits in one fragment yields a single frame.
    """
    max_payload = max(1, mtu - FIXED_LEN)
    chunks = [payload[i : i + max_payload] for i in range(0, len(payload), max_payload)] or [b""]
    total = len(chunks)
    return [
        build_frame(
            chunk, packet_id, total_packets=total, current_packet=idx, src=src, dst=dst
        )
        for idx, chunk in enumerate(chunks)
    ]


@dataclass
class Frame:
    """A parsed frame. crc_ok reports whether the trailing CRC verified."""

    packet_id: int
    total_packets: int
    current_packet: int
    src: int
    dst: int
    payload: bytes
    crc_rx: int
    crc_calc: int

    @property
    def crc_ok(self) -> bool:
        return self.crc_rx == self.crc_calc


def parse_frame(buf: bytes) -> Frame:
    """Parse a single complete frame. Raises ValueError on a malformed buffer."""
    if len(buf) < FIXED_LEN or buf[:2] != MAGIC:
        raise ValueError("not an aa55 frame")
    packet_id, total, cur = struct.unpack(">HHH", buf[2:8])
    src, dst = buf[8], buf[9]
    (dlen,) = struct.unpack(">H", buf[10:12])
    end = HEADER_LEN + dlen
    if len(buf) < end + CRC_LEN:
        raise ValueError("frame shorter than declared payload length")
    payload = buf[HEADER_LEN:end]
    (crc_rx,) = struct.unpack(">H", buf[end : end + CRC_LEN])
    crc_calc = crc16_ccitt_false(buf[:end])
    return Frame(packet_id, total, cur, src, dst, payload, crc_rx, crc_calc)


def iter_frames(buf: bytes):
    """Yield every complete frame found in a byte stream, skipping junk.

    Tolerates leading/interleaved noise by resyncing on the next AA55 magic.
    Returns the number of unconsumed trailing bytes via the final yield being
    absent; callers that stream should keep the remainder and re-feed it.
    """
    i = 0
    n = len(buf)
    while i + FIXED_LEN <= n:
        if buf[i : i + 2] != MAGIC:
            i += 1
            continue
        (dlen,) = struct.unpack(">H", buf[i + 10 : i + 12])
        end = i + HEADER_LEN + dlen + CRC_LEN
        if end > n:
            break
        try:
            yield parse_frame(buf[i:end])
        except ValueError:
            i += 1
            continue
        i = end
