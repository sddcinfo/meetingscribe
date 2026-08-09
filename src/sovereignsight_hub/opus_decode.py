"""Decode the GO3 ch5 audio stream (AudioData / Opus) to 16 kHz s16le PCM.

DECOMPILE-DERIVED, NEEDS HARDWARE VALIDATION. The wire shape is taken from the
decompiled ``AudioDataProto`` and ``OpusProcessor``:

* ``AudioData`` (proto): ``header``(1) ``AudioHeader{sampleRate=1, channels=2,
  bitrate=3, audioType=4}``, ``timestamp``(2), ``dataLength``(3),
  ``opusData``(4, bytes), ``frameLength``(5, packed repeated int).
* The companion app decodes ``opusData`` with libopus (theeasiestway
  ``Opus.decode``), decoder configured for the header's sample rate + channels.

The load-bearing assumption we cannot confirm without the glasses: a single
``AudioData`` may carry SEVERAL concatenated Opus packets in ``opusData``, and
``frameLength`` is the byte length of each one, in order, so a receiver can
split them before decoding. We honour that; if the split does not add up we
fall back to treating ``opusData`` as one packet and flag it. See the README
"Opus / AudioData assumptions" section.

This module keeps its own tiny protobuf reader so the framing/splitting logic is
unit-testable with a fake per-packet decoder, i.e. with no libopus present.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# AudioData field numbers (AudioDataProto).
_AD_HEADER = 1
_AD_OPUS_DATA = 4
_AD_FRAME_LENGTH = 5
# AudioHeader field numbers.
_AH_SAMPLE_RATE = 1
_AH_CHANNELS = 2

# A per-packet decoder maps one Opus packet to s16le PCM bytes.
PacketDecoder = Callable[[bytes], bytes]


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        b = buf[pos]
        result |= (b & 0x7F) << shift
        pos += 1
        if not b & 0x80:
            return result, pos
        shift += 7


def iter_fields(buf: bytes):
    """Yield (field_number, wire_type, value) for a flat protobuf message.

    Length-delimited values come back as raw bytes, varints as ints. Mirrors
    ``inmo_go3.core.protobuf.parse_fields`` but is kept local so decode has no
    cross-package import and tests need nothing installed.
    """
    pos = 0
    n = len(buf)
    while pos < n:
        key, pos = _read_varint(buf, pos)
        fno, wire = key >> 3, key & 0x07
        if wire == 0:
            val, pos = _read_varint(buf, pos)
            yield fno, wire, val
        elif wire == 2:
            length, pos = _read_varint(buf, pos)
            yield fno, wire, buf[pos : pos + length]
            pos += length
        elif wire == 1:
            yield fno, wire, buf[pos : pos + 8]
            pos += 8
        elif wire == 5:
            yield fno, wire, buf[pos : pos + 4]
            pos += 4
        else:
            raise ValueError(f"unsupported wire type {wire}")


def _unpack_varints(blob: bytes) -> list[int]:
    out: list[int] = []
    pos = 0
    n = len(blob)
    while pos < n:
        val, pos = _read_varint(blob, pos)
        out.append(val)
    return out


@dataclass
class AudioDataMessage:
    """A parsed ``AudioData``: the header hints plus the split Opus packets."""

    sample_rate: int = 0
    channels: int = 0
    opus_data: bytes = b""
    frame_lengths: list[int] = field(default_factory=list)

    def packets(self) -> list[bytes]:
        """Split ``opus_data`` into individual Opus packets.

        Uses ``frame_lengths`` when it accounts for exactly the ``opus_data``
        bytes; otherwise treats the whole blob as one packet. An empty
        ``frame_lengths`` (a single-frame message) also yields one packet.
        """
        if not self.frame_lengths:
            return [self.opus_data] if self.opus_data else []
        if sum(self.frame_lengths) != len(self.opus_data):
            logger.warning(
                "frameLength sum %d != opusData len %d; treating as one packet "
                "(NEEDS HARDWARE VALIDATION)",
                sum(self.frame_lengths),
                len(self.opus_data),
            )
            return [self.opus_data] if self.opus_data else []
        out: list[bytes] = []
        pos = 0
        for length in self.frame_lengths:
            out.append(self.opus_data[pos : pos + length])
            pos += length
        return out


def parse_audiodata(payload: bytes) -> AudioDataMessage:
    """Parse an ``AudioData`` submessage (envelope field 3 for AUDIO messages)."""
    msg = AudioDataMessage()
    for fno, wire, value in iter_fields(payload):
        if fno == _AD_HEADER and wire == 2:
            for hfno, _hwire, hval in iter_fields(value):
                if hfno == _AH_SAMPLE_RATE:
                    msg.sample_rate = hval
                elif hfno == _AH_CHANNELS:
                    msg.channels = hval
        elif fno == _AD_OPUS_DATA and wire == 2:
            msg.opus_data = value
        elif fno == _AD_FRAME_LENGTH and wire == 2:
            # Packed repeated int32 (proto3 default packing).
            msg.frame_lengths.extend(_unpack_varints(value))
        elif fno == _AD_FRAME_LENGTH and wire == 0:
            # Tolerate an unpacked encoding too.
            msg.frame_lengths.append(value)
    return msg


class OpusMicDecoder:
    """Turn a stream of ``AudioData`` submessages into 16 kHz s16le PCM.

    The per-packet decoder is injected so the split/reassembly path is testable
    without libopus. In production :func:`make_opuslib_decoder` supplies the
    libopus-backed one, configured for the stream's sample rate + channels.
    """

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        channels: int = 1,
        packet_decoder: PacketDecoder | None = None,
    ) -> None:
        self.sample_rate = sample_rate
        self.channels = channels
        self._decoder = packet_decoder or make_opuslib_decoder(sample_rate, channels)
        self.packets_decoded = 0
        self.decode_errors = 0

    def feed(self, audiodata_payload: bytes) -> bytes:
        """Decode one ``AudioData`` submessage; return concatenated PCM bytes."""
        msg = parse_audiodata(audiodata_payload)
        pcm = bytearray()
        for packet in msg.packets():
            try:
                pcm += self._decoder(packet)
                self.packets_decoded += 1
            except Exception:
                # A single bad Opus frame must not kill the stream; libopus
                # itself recovers on the next packet. Count and continue.
                self.decode_errors += 1
                logger.debug("opus packet decode failed; skipping frame", exc_info=True)
        return bytes(pcm)


def make_opuslib_decoder(sample_rate: int, channels: int) -> PacketDecoder:
    """Return a libopus-backed per-packet decoder (imported lazily).

    Kept out of module import so the pure framing logic (and its tests) never
    require ``opuslib`` or a system ``libopus``. Raises a clear error only when
    an actual decode is attempted without the library available.
    """
    decoder_holder: dict[str, object] = {}
    # Opus frames run up to 120 ms; size the output buffer for that at this rate.
    max_samples = max(1, int(sample_rate * 0.120))

    def decode(packet: bytes) -> bytes:
        dec = decoder_holder.get("dec")
        if dec is None:
            try:
                import opuslib
            except ImportError as exc:  # pragma: no cover - environment-dependent
                raise RuntimeError(
                    "opuslib (and a system libopus) is required to decode the GO3 "
                    "Opus stream; install libopus0 + `opuslib`, or capture raw and "
                    "decode offline. See the README."
                ) from exc
            dec = opuslib.Decoder(sample_rate, channels)
            decoder_holder["dec"] = dec
        return dec.decode(packet, max_samples)

    return decode


def silence_decoder(sample_rate: int, channels: int, frame_ms: int = 20) -> PacketDecoder:
    """A decoder that emits silence sized to one frame, for offline dry-runs.

    Exercises the full mic pump (parse -> split -> pipe write) with no libopus
    and no real audio, so ``--dry-run`` can validate the wiring end to end.
    """
    frame_bytes = int(sample_rate * frame_ms / 1000) * 2 * channels

    def decode(_packet: bytes) -> bytes:
        return b"\x00" * frame_bytes

    return decode
