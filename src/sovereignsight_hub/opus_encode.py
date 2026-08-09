"""Encode 16 kHz s16le mono PCM to the GO3 ch5 audio stream (AudioData / Opus).

DECOMPILE-DERIVED, NEEDS HARDWARE VALIDATION. This is the mirror of
``opus_decode``: it takes 16 kHz s16le mono PCM (from the TTS source), splits it
into fixed Opus frames, encodes each with libopus, and packs the packets into
``AudioData`` submessages ready for the audio-out sink to wrap in the MessageProto
AUDIO envelope, aa55-frame, and send on ch5.

Wire shape (the same proto the decode side reverses, so a roundtrip is exact):

* ``AudioData``: ``header``(1) ``AudioHeader{sampleRate=1, channels=2, bitrate=3,
  audioType=4}``, ``timestamp``(2), ``dataLength``(3), ``opusData``(4, bytes),
  ``frameLength``(5, packed repeated int).
* We concatenate several Opus packets into one ``opusData`` and list each
  packet's byte length, in order, in ``frameLength``. That is the load-bearing
  assumption the mic decode side already honours (see ``opus_decode``): the
  encode side produces exactly that layout so the receiver can split before
  decoding. NEEDS HARDWARE VALIDATION that the glasses accept a phone->glasses
  AudioData built this way (the app's own TTS plays over an Android audio device,
  not this ch5 AudioData path, so the whole encode direction is a hypothesis).

The protobuf writer is kept local (mirroring ``opus_decode``'s local reader) so
the frame-building path is unit-testable with a fake per-frame encoder, i.e.
with no ``opuslib`` and no ``inmo_go3`` installed. The aa55 framing + ch5 send
lives in :mod:`audio_out`, which is the hardware path.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

logger = logging.getLogger(__name__)

# AudioData field numbers (AudioDataProto), matching opus_decode.
_AD_HEADER = 1
_AD_TIMESTAMP = 2
_AD_DATA_LENGTH = 3
_AD_OPUS_DATA = 4
_AD_FRAME_LENGTH = 5
# AudioHeader field numbers.
_AH_SAMPLE_RATE = 1
_AH_CHANNELS = 2
_AH_BITRATE = 3
_AH_AUDIO_TYPE = 4

# AudioModelTypeProto.AudioModelType. The TTS audio we emit is a synthesized
# timbre, so AUDIO_TTS_TIMBRE(0) is the natural type; being the proto3 default it
# is omitted on the wire (byte-identical to leaving audioType unset).
AUDIO_TTS_TIMBRE = 0

# A per-frame encoder maps one s16le PCM frame to one Opus packet.
FrameEncoder = Callable[[bytes], bytes]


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


def build_audio_header(
    sample_rate: int, channels: int, *, bitrate: int = 0, audio_type: int = 0
) -> bytes:
    """Serialize an ``AudioHeader``. sampleRate + channels always ride so the
    receiver knows the stream format; bitrate/audioType are omitted when default.
    """
    out = _pb_varint(_AH_SAMPLE_RATE, sample_rate) + _pb_varint(_AH_CHANNELS, channels)
    if bitrate:
        out += _pb_varint(_AH_BITRATE, bitrate)
    if audio_type:
        out += _pb_varint(_AH_AUDIO_TYPE, audio_type)
    return out


def build_audiodata(
    packets: list[bytes],
    *,
    sample_rate: int = 16000,
    channels: int = 1,
    timestamp: int = 0,
    bitrate: int = 0,
    audio_type: int = 0,
    data_length: int | None = None,
) -> bytes:
    """Serialize an ``AudioData`` submessage from a list of Opus packets.

    ``opusData`` is the packets concatenated; ``frameLength`` is their byte
    lengths in order (packed). ``dataLength`` defaults to the total opusData byte
    count; its exact semantics (opus byte count vs decoded sample count) are
    unconfirmed, so it is overridable and omitted when there is no payload. This
    is the inverse of :func:`opus_decode.parse_audiodata`.
    """
    header = build_audio_header(sample_rate, channels, bitrate=bitrate, audio_type=audio_type)
    opus = b"".join(packets)
    out = _pb_len(_AD_HEADER, header)
    if timestamp:
        out += _pb_varint(_AD_TIMESTAMP, timestamp)
    if opus:
        length = len(opus) if data_length is None else data_length
        if length:
            out += _pb_varint(_AD_DATA_LENGTH, length)
        out += _pb_len(_AD_OPUS_DATA, opus)
        packed = b"".join(_varint(len(p)) for p in packets)
        out += _pb_len(_AD_FRAME_LENGTH, packed)
    return out


def wrap_audio_envelope(audiodata: bytes) -> bytes:
    """Wrap an ``AudioData`` submessage in a MessageProto AUDIO envelope.

    MSG_TYPE(2) defaults to AUDIO(0) and is omitted (proto3), so the envelope is
    just field 3 = the AudioData submessage. This is the exact inverse of
    ``audio_source.extract_audiodata``; the transport applies aa55 + CRC on top.
    """
    return _pb_len(3, audiodata)


class OpusTtsEncoder:
    """Turn a stream of 16 kHz s16le PCM into ``AudioData`` submessages.

    The per-frame encoder is injected so the framing/packing path is testable
    without libopus. In production :func:`make_opuslib_encoder` supplies the
    libopus-backed one. Two buffers absorb the mismatch between arbitrary input
    chunk sizes and the fixed encode geometry: PCM is buffered into whole frames,
    and encoded packets are buffered into fixed-size messages. Call :meth:`flush`
    at end-of-utterance to emit the tail (a short final frame is zero-padded).
    """

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        channels: int = 1,
        frame_ms: int = 20,
        packets_per_message: int = 3,
        packet_encoder: FrameEncoder | None = None,
        audio_type: int = AUDIO_TTS_TIMBRE,
        emit_data_length: bool = True,
    ) -> None:
        if packets_per_message < 1:
            raise ValueError("packets_per_message must be >= 1")
        self.sample_rate = sample_rate
        self.channels = channels
        self.frame_ms = frame_ms
        self.frame_bytes = int(sample_rate * frame_ms / 1000) * 2 * channels
        self.packets_per_message = packets_per_message
        self.audio_type = audio_type
        self.emit_data_length = emit_data_length
        self._encoder = packet_encoder or make_opuslib_encoder(sample_rate, channels)
        self._pcm_residual = bytearray()
        self._packet_buf: list[bytes] = []
        self._timestamp = 0
        self.packets_encoded = 0
        self.messages_built = 0
        self.encode_errors = 0

    def encode(self, pcm: bytes) -> list[bytes]:
        """Feed PCM; return zero or more complete ``AudioData`` submessages.

        A partial trailing frame is carried to the next call, so TTS/HTTP chunk
        boundaries that do not align to a frame never corrupt the stream.
        """
        self._pcm_residual += pcm
        self._encode_whole_frames()
        return self._emit_messages()

    def flush(self) -> list[bytes]:
        """Encode any residual PCM (zero-padded to a full frame) and emit all
        buffered packets, so nothing is left in flight after an utterance.
        """
        if self._pcm_residual:
            pad = self.frame_bytes - len(self._pcm_residual)
            if 0 < pad < self.frame_bytes:
                self._pcm_residual += b"\x00" * pad
            self._encode_whole_frames()
        return self._emit_messages(flush=True)

    def _encode_whole_frames(self) -> None:
        while len(self._pcm_residual) >= self.frame_bytes:
            frame = bytes(self._pcm_residual[: self.frame_bytes])
            del self._pcm_residual[: self.frame_bytes]
            try:
                self._packet_buf.append(self._encoder(frame))
                self.packets_encoded += 1
            except Exception:
                # A single bad frame must not kill the utterance; count and skip,
                # the same tolerance the decode side gives a bad packet.
                self.encode_errors += 1
                logger.debug("opus frame encode failed; skipping frame", exc_info=True)

    def _emit_messages(self, *, flush: bool = False) -> list[bytes]:
        out: list[bytes] = []
        while len(self._packet_buf) >= self.packets_per_message:
            group = self._packet_buf[: self.packets_per_message]
            del self._packet_buf[: self.packets_per_message]
            out.append(self._build_message(group))
        if flush and self._packet_buf:
            out.append(self._build_message(self._packet_buf))
            self._packet_buf = []
        return out

    def _build_message(self, packets: list[bytes]) -> bytes:
        data_length = None if self.emit_data_length else 0
        ad = build_audiodata(
            packets,
            sample_rate=self.sample_rate,
            channels=self.channels,
            timestamp=self._timestamp,
            audio_type=self.audio_type,
            data_length=data_length,
        )
        # Advance the stream clock by the audio these packets represent so the
        # receiver can order/schedule playback (ms is the natural unit here).
        self._timestamp += len(packets) * self.frame_ms
        self.messages_built += 1
        return ad


def make_opuslib_encoder(
    sample_rate: int, channels: int, *, application: str = "voip"
) -> FrameEncoder:
    """Return a libopus-backed per-frame encoder (imported lazily).

    Kept out of module import so the pure framing logic (and its tests) never
    require ``opuslib`` or a system ``libopus``. Raises a clear error only when
    an actual encode is attempted without the library available.
    """
    encoder_holder: dict[str, object] = {}

    def encode(frame: bytes) -> bytes:
        enc = encoder_holder.get("enc")
        if enc is None:
            try:
                import opuslib
            except ImportError as exc:  # pragma: no cover - environment-dependent
                raise RuntimeError(
                    "opuslib (and a system libopus) is required to encode the GO3 "
                    "Opus stream; install libopus0 + `opuslib`. See the README."
                ) from exc
            enc = opuslib.Encoder(sample_rate, channels, application)
            encoder_holder["enc"] = enc
        frame_size = (len(frame) // 2) // channels
        return enc.encode(frame, frame_size)

    return encode


def null_encoder(
    sample_rate: int, channels: int, frame_ms: int = 20, packet_bytes: int = 20
) -> FrameEncoder:
    """A fake encoder that maps a frame to a fixed-size placeholder packet.

    Exercises the full speaker pump (frame split -> pack -> AudioData -> send)
    with no libopus and no real audio, so ``--dry-run`` validates the wiring end
    to end. The placeholder is derived from the frame so distinct frames yield
    distinct packet bytes (the frameLength split still sums exactly).
    """

    def encode(frame: bytes) -> bytes:
        seed = (frame[0] if frame else 0) & 0xFF
        return bytes(((seed + i) % 251) for i in range(packet_bytes))

    return encode
