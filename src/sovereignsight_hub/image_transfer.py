"""Reassemble an off-device image transfer (screenshot / photo / media) to bytes.

DECOMPILE-DERIVED, NEEDS HARDWARE VALIDATION. This is the receive half of
workstream D: turn the GO3's incoming binary image transfer into a complete
image file. It is deliberately hermetic (its own protobuf reader via
``opus_decode.iter_fields``, no inmo driver, no Bluetooth) so the framing and
chunk-reassembly logic is unit-testable from fixtures.

Two layers of reassembly, both taken from the decompile:

1. **Transport-frame reassembly** (:class:`MediaFrameReassembler`). The aa55
   frame carries ``packetId`` / ``totalPackets`` / ``currentPacket``; a payload
   too large for one fragment is split across frames sharing a packetId. This
   mirrors the app's ``BluetoothPacketParser`` (assemble when
   ``receivedPackets.size() == totalPackets``, join fragments 0..N in order) and
   the hub's own ``AudioReassembler``. A multi-KB screenshot arrives this way.

2. **Application-level image extraction + chunk accumulation**
   (:class:`ImageAssembler`). Once frames are joined into a MessageProto
   envelope, the image bytes live in one of three carriers, per the decompiled
   ``BleProtocolManager`` receive dispatch:

   * **IMAGE** envelope (msgType IMAGE=1, field 4) ->
     ``ImageData{imageData(4), imageType(5)}``. A screenshot is
     ``imageType=IAMGE_SCREENSHOT_IDENTIFY``; ``BleProtocolManager.imageByteProcess``
     reads ``imageData.getImageData().toByteArray()`` and hands it to
     ``ScreenShotProbufProcessManager.pushImage`` (single-shot, already whole
     after frame reassembly).
   * **PHOTO_TRANSLATE** envelope (msgType 32, field 35) ->
     ``PhotoTranslate.photoTranslateInfo.photoTranslateData(2)``, the on-glasses
     photo-translate image (single-shot).
   * **FILE_LOG_BIN_DATA** envelope (msgType 36, field 39) ->
     ``FileLogBinData{fileDataMainMcu(3)/fileDataBleMcu(6)}`` with a
     ``totalSize`` and a per-file name. The app's ``FileChunkAssembler``
     accumulates successive same-file chunks until ``totalSize`` is reached; we
     do the same (:class:`FileChunkAssembler`). Chunk ORDERING/keying is the
     load-bearing assumption to confirm on hardware (README section H): the
     proto has no explicit chunk index, so we append in arrival order keyed by
     (timestamp, fileName) and complete at ``totalSize`` or ``fileIsReceived``.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Protocol

from .opus_decode import iter_fields

logger = logging.getLogger(__name__)

# Envelope (MessageProto.Message) field numbers and the MessageType values that
# select an image carrier. Verbatim from the decompiled EnvelopeField /
# MessageType enums.
_ENV_MSG_TYPE = 2
_ENV_IMAGE = 4
_ENV_PHOTO_TRANSLATE = 35
_ENV_FILE_LOG_BIN_DATA = 39

_MSG_TYPE_IMAGE = 1
_MSG_TYPE_PHOTO_TRANSLATE = 32
_MSG_TYPE_FILE_LOG_BIN_DATA = 36

# ImageDataProto field numbers.
_IMG_TIMESTAMP = 1
_IMG_WIDTH = 2
_IMG_HEIGHT = 3
_IMG_DATA = 4
_IMG_TYPE = 5
_IMG_IS_RECEIVED = 6

# ImageModelTypeProto.ImageModelType values (decompile spelling "IAMGE" kept).
IMAGE_TYPE_AR_IDENTIFY = 0
IMAGE_TYPE_SPEED_NOTE_IDENTIFY = 1
IMAGE_TYPE_SCREENSHOT_IDENTIFY = 2

_IMAGE_TYPE_NAMES = {
    IMAGE_TYPE_AR_IDENTIFY: "ar_identify",
    IMAGE_TYPE_SPEED_NOTE_IDENTIFY: "speed_note",
    IMAGE_TYPE_SCREENSHOT_IDENTIFY: "screenshot",
}

# FileLogBinDataProto field numbers.
_FLB_TIMESTAMP = 1
_FLB_NAME_MAIN = 2
_FLB_DATA_MAIN = 3
_FLB_TOTAL_MAIN = 4
_FLB_NAME_BLE = 5
_FLB_DATA_BLE = 6
_FLB_TOTAL_BLE = 7
_FLB_IS_RECEIVED = 8
_FLB_IS_ERROR = 9

# PhotoTranslateProto / PhotoTranslateInfo field numbers.
_PT_MSG_TYPE = 1
_PT_INFO = 2
_PTI_TARGET_LANGUAGE = 1
_PTI_DATA = 2


class MediaFrameReassembler:
    """Rejoin aa55 transport fragments that share a packetId, in order.

    A large image protobuf is split across frames with one packetId and
    ascending currentPacket. Buffer by packetId until all totalPackets pieces
    arrive, then surface the joined payload. Single-fragment payloads pass
    straight through. Mirrors ``BluetoothPacketParser.assembleCompleteData``.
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


@dataclass
class ImageDataRecord:
    """A parsed ImageData submessage (the screenshot / AR / speed-note carrier)."""

    timestamp: int = 0
    width: int = 0
    height: int = 0
    image_type: int = IMAGE_TYPE_AR_IDENTIFY
    image_is_received: bool = False
    data: bytes = b""

    @property
    def type_name(self) -> str:
        return _IMAGE_TYPE_NAMES.get(self.image_type, f"type_{self.image_type}")


@dataclass
class FileLogBinDataRecord:
    """A parsed FileLogBinData submessage (the chunked file-transfer carrier)."""

    timestamp: int = 0
    name_main: str = ""
    data_main: bytes = b""
    total_main: int = 0
    name_ble: str = ""
    data_ble: bytes = b""
    total_ble: int = 0
    is_received: bool = False
    is_error: bool = False


@dataclass
class PhotoTranslateRecord:
    """A parsed PhotoTranslate submessage (on-glasses photo-translate image)."""

    msg_type: int = 0
    target_language: str = ""
    data: bytes = b""


@dataclass
class IncomingImage:
    """A completed off-device image ready to write to disk / send to vision."""

    data: bytes
    source: str  # "screenshot" | "photo_translate" | "file_log:<mcu>"
    name: str = ""
    image_type: str = ""
    width: int = 0
    height: int = 0
    target_language: str = ""

    def __len__(self) -> int:
        return len(self.data)


def parse_image_data(sub: bytes) -> ImageDataRecord:
    """Parse an ImageData submessage (envelope field 4 for IMAGE messages)."""
    rec = ImageDataRecord()
    for fno, wire, value in iter_fields(sub):
        if fno == _IMG_TIMESTAMP and wire == 0:
            rec.timestamp = value
        elif fno == _IMG_WIDTH and wire == 0:
            rec.width = value
        elif fno == _IMG_HEIGHT and wire == 0:
            rec.height = value
        elif fno == _IMG_DATA and wire == 2:
            rec.data = value
        elif fno == _IMG_TYPE and wire == 0:
            rec.image_type = value
        elif fno == _IMG_IS_RECEIVED and wire == 0:
            rec.image_is_received = bool(value)
    return rec


def parse_file_log_bin_data(sub: bytes) -> FileLogBinDataRecord:
    """Parse a FileLogBinData submessage (envelope field 39)."""
    rec = FileLogBinDataRecord()
    for fno, wire, value in iter_fields(sub):
        if fno == _FLB_TIMESTAMP and wire == 0:
            rec.timestamp = value
        elif fno == _FLB_NAME_MAIN and wire == 2:
            rec.name_main = value.decode("utf-8", "replace")
        elif fno == _FLB_DATA_MAIN and wire == 2:
            rec.data_main = value
        elif fno == _FLB_TOTAL_MAIN and wire == 0:
            rec.total_main = value
        elif fno == _FLB_NAME_BLE and wire == 2:
            rec.name_ble = value.decode("utf-8", "replace")
        elif fno == _FLB_DATA_BLE and wire == 2:
            rec.data_ble = value
        elif fno == _FLB_TOTAL_BLE and wire == 0:
            rec.total_ble = value
        elif fno == _FLB_IS_RECEIVED and wire == 0:
            rec.is_received = bool(value)
        elif fno == _FLB_IS_ERROR and wire == 0:
            rec.is_error = bool(value)
    return rec


def parse_photo_translate(sub: bytes) -> PhotoTranslateRecord:
    """Parse a PhotoTranslate submessage (envelope field 35)."""
    rec = PhotoTranslateRecord()
    for fno, wire, value in iter_fields(sub):
        if fno == _PT_MSG_TYPE and wire == 0:
            rec.msg_type = value
        elif fno == _PT_INFO and wire == 2:
            for ifno, iwire, ival in iter_fields(value):
                if ifno == _PTI_TARGET_LANGUAGE and iwire == 2:
                    rec.target_language = ival.decode("utf-8", "replace")
                elif ifno == _PTI_DATA and iwire == 2:
                    rec.data = ival
    return rec


def classify_envelope(envelope_payload: bytes) -> tuple[int | None, dict[int, bytes]]:
    """Return (msg_type, {carrier_field: sub_bytes}) for one envelope.

    ``msg_type`` is the explicit MSG_TYPE varint, or None when omitted (proto3
    default AUDIO=0). We collect the image-carrier submessages by field number so
    the assembler can pick the right one even if MSG_TYPE was elided.
    """
    msg_type: int | None = None
    carriers: dict[int, bytes] = {}
    for fno, wire, value in iter_fields(envelope_payload):
        if fno == _ENV_MSG_TYPE and wire == 0:
            msg_type = value
        elif fno in (_ENV_IMAGE, _ENV_PHOTO_TRANSLATE, _ENV_FILE_LOG_BIN_DATA) and wire == 2:
            carriers[fno] = value
    return msg_type, carriers


class FileChunkAssembler:
    """Accumulate FileLogBinData chunks for one file until it is complete.

    The FileLogBinData proto has no explicit chunk index, so chunks are appended
    in ARRIVAL ORDER and the file is complete when the accumulated length reaches
    the declared ``total_size`` (or a chunk sets ``fileIsReceived``). A single
    chunk whose data already equals ``total_size`` completes at once. Keyed by
    (timestamp, file_name), mirroring the app's ``FileChunkAssembler``.

    Ordering + keying is a HARDWARE-VALIDATION assumption (README section H).
    """

    def __init__(self) -> None:
        self._buffers: dict[tuple[int, str], bytearray] = {}
        self._total: dict[tuple[int, str], int] = {}

    def add(
        self, *, timestamp: int, name: str, chunk: bytes, total_size: int, is_received: bool
    ) -> bytes | None:
        key = (timestamp, name)
        buf = self._buffers.setdefault(key, bytearray())
        buf.extend(chunk)
        if total_size > 0:
            self._total[key] = total_size
        declared = self._total.get(key, 0)
        done = (declared > 0 and len(buf) >= declared) or is_received
        if not done:
            return None
        data = bytes(buf)
        del self._buffers[key]
        self._total.pop(key, None)
        if declared > 0 and len(data) != declared:
            logger.warning(
                "file %r reassembled %d bytes != declared total %d (NEEDS HARDWARE VALIDATION)",
                name,
                len(data),
                declared,
            )
        return data


class ImageAssembler:
    """Turn reassembled envelope payloads into completed images.

    Feed it envelope payloads (already frame-reassembled). It returns an
    :class:`IncomingImage` when one is complete, else ``None`` (a mid-transfer
    file chunk). Screenshot and photo-translate images are single-shot; file-log
    transfers accumulate through :class:`FileChunkAssembler`.
    """

    def __init__(self) -> None:
        self._files = FileChunkAssembler()
        self.images_completed = 0

    def feed(self, envelope_payload: bytes) -> IncomingImage | None:
        msg_type, carriers = classify_envelope(envelope_payload)
        if _ENV_IMAGE in carriers and msg_type in (None, _MSG_TYPE_IMAGE):
            return self._from_image_data(carriers[_ENV_IMAGE])
        if _ENV_PHOTO_TRANSLATE in carriers and msg_type in (None, _MSG_TYPE_PHOTO_TRANSLATE):
            return self._from_photo_translate(carriers[_ENV_PHOTO_TRANSLATE])
        if _ENV_FILE_LOG_BIN_DATA in carriers and msg_type in (None, _MSG_TYPE_FILE_LOG_BIN_DATA):
            return self._from_file_log(carriers[_ENV_FILE_LOG_BIN_DATA])
        return None

    def _complete(self, image: IncomingImage) -> IncomingImage:
        self.images_completed += 1
        return image

    def _from_image_data(self, sub: bytes) -> IncomingImage | None:
        rec = parse_image_data(sub)
        if not rec.data:
            return None
        return self._complete(
            IncomingImage(
                data=rec.data,
                source="screenshot"
                if rec.image_type == IMAGE_TYPE_SCREENSHOT_IDENTIFY
                else "image",
                image_type=rec.type_name,
                width=rec.width,
                height=rec.height,
            )
        )

    def _from_photo_translate(self, sub: bytes) -> IncomingImage | None:
        rec = parse_photo_translate(sub)
        if not rec.data:
            return None
        return self._complete(
            IncomingImage(
                data=rec.data,
                source="photo_translate",
                image_type="photo_translate",
                target_language=rec.target_language,
            )
        )

    def _from_file_log(self, sub: bytes) -> IncomingImage | None:
        rec = parse_file_log_bin_data(sub)
        # The transfer can populate the main-MCU or BLE-MCU carrier; try each.
        for mcu, name, chunk, total in (
            ("main", rec.name_main, rec.data_main, rec.total_main),
            ("ble", rec.name_ble, rec.data_ble, rec.total_ble),
        ):
            if not name or not chunk:
                continue
            data = self._files.add(
                timestamp=rec.timestamp,
                name=name,
                chunk=chunk,
                total_size=total,
                is_received=rec.is_received,
            )
            if data is not None:
                return self._complete(IncomingImage(data=data, source=f"file_log:{mcu}", name=name))
        return None


# Envelope builders (used by the offline fake source and by fixtures). Kept
# local so the fake needs no inmo driver; the field layout matches the parsers
# above and the decompiled ProtocolGenerateHelper.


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


def build_image_envelope(
    image_bytes: bytes,
    *,
    image_type: int = IMAGE_TYPE_SCREENSHOT_IDENTIFY,
    width: int = 0,
    height: int = 0,
    timestamp: int = 0,
) -> bytes:
    """Build an IMAGE envelope carrying an ImageData (as the glasses send it).

    Mirrors ``ProtocolGenerateHelper``'s image message: ``Message{msgType=IMAGE,
    image=ImageData{...}}``. Fields ascend and proto3 defaults are omitted.
    """
    img = bytearray()
    if timestamp:
        img += _pb_varint(_IMG_TIMESTAMP, timestamp)
    if width:
        img += _pb_varint(_IMG_WIDTH, width)
    if height:
        img += _pb_varint(_IMG_HEIGHT, height)
    img += _pb_len(_IMG_DATA, image_bytes)
    if image_type:
        img += _pb_varint(_IMG_TYPE, image_type)
    return _pb_varint(_ENV_MSG_TYPE, _MSG_TYPE_IMAGE) + _pb_len(_ENV_IMAGE, bytes(img))


def build_photo_translate_envelope(
    image_bytes: bytes, *, target_language: str = "", msg_type: int = 0
) -> bytes:
    """Build a PHOTO_TRANSLATE envelope carrying the photo-translate image."""
    info = bytearray()
    if target_language:
        info += _pb_len(_PTI_TARGET_LANGUAGE, target_language.encode("utf-8"))
    info += _pb_len(_PTI_DATA, image_bytes)
    pt = bytearray()
    if msg_type:
        pt += _pb_varint(_PT_MSG_TYPE, msg_type)
    pt += _pb_len(_PT_INFO, bytes(info))
    return _pb_varint(_ENV_MSG_TYPE, _MSG_TYPE_PHOTO_TRANSLATE) + _pb_len(
        _ENV_PHOTO_TRANSLATE, bytes(pt)
    )


def build_file_log_envelope(
    chunk: bytes,
    *,
    name: str,
    total_size: int,
    timestamp: int = 0,
    is_received: bool = False,
    ble: bool = False,
) -> bytes:
    """Build a FILE_LOG_BIN_DATA envelope carrying one file chunk (main or BLE MCU)."""
    name_f, data_f, total_f = (
        (_FLB_NAME_BLE, _FLB_DATA_BLE, _FLB_TOTAL_BLE)
        if ble
        else (_FLB_NAME_MAIN, _FLB_DATA_MAIN, _FLB_TOTAL_MAIN)
    )
    flb = bytearray()
    if timestamp:
        flb += _pb_varint(_FLB_TIMESTAMP, timestamp)
    flb += _pb_len(name_f, name.encode("utf-8"))
    flb += _pb_len(data_f, chunk)
    if total_size:
        flb += _pb_varint(total_f, total_size)
    if is_received:
        flb += _pb_varint(_FLB_IS_RECEIVED, 1)
    return _pb_varint(_ENV_MSG_TYPE, _MSG_TYPE_FILE_LOG_BIN_DATA) + _pb_len(
        _ENV_FILE_LOG_BIN_DATA, bytes(flb)
    )


class FrameLike(Protocol):
    """The transport-frame shape the image pump reads (inmo ``framing.Frame``)."""

    packet_id: int
    total_packets: int
    current_packet: int
    payload: bytes


def iter_completed_images(
    frames: Iterable[FrameLike],
    *,
    reassembler: MediaFrameReassembler | None = None,
    assembler: ImageAssembler | None = None,
) -> Iterator[IncomingImage]:
    """Pump transport frames -> frame reassembly -> image assembly.

    Pure and hermetic: takes any iterable of frame-like objects (real driver
    frames on hardware, fixture frames in tests) and yields each completed
    image. Reused by the media session and by the reassembly unit tests.
    """
    reassembler = reassembler or MediaFrameReassembler()
    assembler = assembler or ImageAssembler()
    for frame in frames:
        joined = reassembler.add(
            packet_id=frame.packet_id,
            total_packets=frame.total_packets,
            current_packet=frame.current_packet,
            payload=frame.payload,
        )
        if joined is None:
            continue
        image = assembler.feed(joined)
        if image is not None:
            yield image
