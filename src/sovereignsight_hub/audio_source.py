"""Sources of GO3 ch5 audio: the real driver-backed one and an offline fake.

Both yield raw ``AudioData`` submessages (envelope field 3). The mic bridge owns
the Opus decoder, so a source never touches libopus. This split keeps the
fragment-reassembly and envelope-extraction logic (below) unit-testable with no
Bluetooth stack and no libopus.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from typing import Protocol

from .opus_decode import iter_fields

logger = logging.getLogger(__name__)

# Envelope field numbers (inmo_go3.core.enums mirror). AUDIO submessage is field
# 3; MSG_TYPE is field 2 and defaults to AUDIO(0), so it is omitted on the wire.
_ENV_MSG_TYPE = 2
_ENV_AUDIO = 3
_MSG_TYPE_AUDIO = 0


class AudioReassembler:
    """Rejoin transport fragments that share a packetId before protobuf parse.

    An AUDIO protobuf larger than one fragment payload (~230 bytes) is split
    across frames with the same packetId and increasing currentPacket. A single
    fragment parses as a truncated protobuf, so buffer until all totalPackets
    pieces arrive, then surface the joined payload. Mirrors the inmo mic
    reassembler; kept here so the mic bridge does not import a private CLI symbol.
    """

    def __init__(self) -> None:
        self._parts: dict[int, dict[int, bytes]] = {}

    def add(
        self, *, packet_id: int, total_packets: int, current_packet: int, payload: bytes
    ) -> bytes | None:
        if total_packets <= 1:
            return payload
        parts = self._parts.setdefault(packet_id, {})
        parts[current_packet] = payload
        if len(parts) < total_packets:
            return None
        joined = b"".join(parts[i] for i in range(total_packets))
        del self._parts[packet_id]
        return joined


def extract_audiodata(envelope_payload: bytes) -> bytes | None:
    """Return the ``AudioData`` submessage bytes from one envelope, else None.

    An envelope is an AUDIO message when its MSG_TYPE is absent (proto3 omits the
    default AUDIO=0) or explicitly AUDIO. The AudioData rides in field 3.
    """
    msg_type = None
    audio_sub = None
    for fno, wire, value in iter_fields(envelope_payload):
        if fno == _ENV_MSG_TYPE and wire == 0:
            msg_type = value
        elif fno == _ENV_AUDIO and wire == 2:
            audio_sub = value
    if msg_type not in (None, _MSG_TYPE_AUDIO):
        return None
    return audio_sub


class Go3AudioSource(Protocol):
    """A prepared GO3 audio source yielding AudioData submessages."""

    def prepare(self) -> None: ...

    def frames(self) -> Iterator[bytes]: ...

    def close(self) -> None: ...


class InmoMicSource:
    """Real source: bond, open ch5, enter translation, capture the audio stream.

    HARDWARE PATH, never exercised offline or in tests. Every Bluetooth touch is
    lazy-imported from the inmo driver so importing this module needs no BlueZ.
    ``prepare`` performs the hardware-validated bring-up (bond + switch-to-
    translation + language/pickup config + start-recording); ``frames`` reads the
    ch5 stream, reassembles fragments, and yields AudioData submessages.
    """

    def __init__(
        self,
        *,
        mac: str,
        source_language: str,
        target_language: str,
        pickup: str = "omni",
        mode: str = "simultaneous",
        online: bool = True,
        recv_timeout: float = 1.0,
    ) -> None:
        self.mac = mac
        self.source_language = source_language
        self.target_language = target_language
        self.pickup = pickup
        self.mode = mode
        self.online = online
        self.recv_timeout = recv_timeout
        self._session = None

    def prepare(self) -> None:
        from inmo_go3.core import enums, messages, transport

        from .messages_ext import translation_setting_with_pickup

        # Encrypted bond is what ch5 requires; idempotent if already bonded.
        transport.ensure_bond(self.mac)
        self._session = transport.connect(self.mac)
        mode = (
            enums.TranslationModeType.DIALOGUE
            if self.mode == "dialogue"
            else enums.TranslationModeType.SIMULTANEOUS
        )
        self._session.send_payload(messages.switch_translation_open(mode))
        self._session.send_payload(
            translation_setting_with_pickup(
                self.source_language,
                self.target_language,
                pickup=self.pickup,
                mode=mode,
                online=self.online,
            )
        )
        self._session.send_payload(messages.ai_start_recording())
        logger.info("inmo mic source prepared: mac=%s pickup=%s", self.mac, self.pickup)

    def frames(self) -> Iterator[bytes]:
        if self._session is None:
            raise RuntimeError("prepare() must run before frames()")
        reassembler = AudioReassembler()
        while True:
            for frame in self._session.recv_frames(self.recv_timeout):
                payload = reassembler.add(
                    packet_id=frame.packet_id,
                    total_packets=frame.total_packets,
                    current_packet=frame.current_packet,
                    payload=frame.payload,
                )
                if payload is None:
                    continue
                audio = extract_audiodata(payload)
                if audio:
                    yield audio

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
            self._session = None


class FakeAudioSource:
    """Offline source: emit a fixed number of synthetic AudioData messages.

    Used by ``--dry-run`` and by tests. It builds real ``AudioData`` protobufs
    (header 16 kHz/mono + a frameLength-split opusData of placeholder bytes) so
    the parse/split path is exercised without any Bluetooth or libopus. The
    placeholder Opus bytes decode to silence only under a fake/silence decoder.
    """

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        channels: int = 1,
        message_count: int = 20,
        frames_per_message: int = 3,
        frame_bytes: int = 40,
        interval_s: float = 0.02,
    ) -> None:
        self.sample_rate = sample_rate
        self.channels = channels
        self.message_count = message_count
        self.frames_per_message = frames_per_message
        self.frame_bytes = frame_bytes
        self.interval_s = interval_s
        self.prepared = False

    def prepare(self) -> None:
        self.prepared = True

    def _build_audiodata(self, seq: int) -> bytes:
        # Built with a local protobuf encoder so the fake needs no inmo driver.
        header = _pb_varint(1, self.sample_rate) + _pb_varint(2, self.channels)
        opus = bytes(((seq + i) % 251) for i in range(self.frame_bytes * self.frames_per_message))
        packed_lengths = b"".join(_varint(self.frame_bytes) for _ in range(self.frames_per_message))
        return (
            _pb_len(1, header)  # header
            + _pb_varint(2, seq)  # timestamp
            + _pb_len(4, opus)  # opusData
            + _pb_len(5, packed_lengths)  # frameLength (packed)
        )

    def frames(self) -> Iterator[bytes]:
        for seq in range(self.message_count):
            yield self._build_audiodata(seq)
            if self.interval_s:
                time.sleep(self.interval_s)

    def close(self) -> None:
        self.prepared = False


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_varint(field_no: int, value: int) -> bytes:
    return _varint((field_no << 3) | 0) + _varint(value)


def _pb_len(field_no: int, data: bytes) -> bytes:
    return _varint((field_no << 3) | 2) + _varint(len(data)) + data
