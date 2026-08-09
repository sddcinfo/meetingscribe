"""Tiny protobuf + view-event builders shared by the hermetic tests.

Kept dependency-free (no inmo driver, no libopus) so the framing/dedupe/queue
tests run anywhere pytest does.
"""

from __future__ import annotations

import json


def varint(value: int) -> bytes:
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def pb_varint(field_no: int, value: int) -> bytes:
    return varint((field_no << 3) | 0) + varint(value)


def pb_len(field_no: int, data: bytes) -> bytes:
    return varint((field_no << 3) | 2) + varint(len(data)) + data


def build_audiodata(
    packets: list[bytes],
    *,
    sample_rate: int = 16000,
    channels: int = 1,
    with_framelength: bool = True,
    frame_lengths: list[int] | None = None,
) -> bytes:
    """Build an AudioData submessage from a list of Opus packets.

    ``frame_lengths`` overrides the per-packet byte lengths (to force a mismatch
    for the fallback test); by default they match ``packets`` exactly.
    """
    header = pb_varint(1, sample_rate) + pb_varint(2, channels)
    opus = b"".join(packets)
    out = pb_len(1, header) + pb_varint(2, 12345) + pb_len(4, opus)
    if with_framelength:
        lengths = frame_lengths if frame_lengths is not None else [len(p) for p in packets]
        packed = b"".join(varint(n) for n in lengths)
        out += pb_len(5, packed)
    return out


def build_audio_envelope(audiodata: bytes) -> bytes:
    """Wrap an AudioData in an AUDIO envelope (field 3, no explicit msg_type)."""
    return pb_len(3, audiodata)


def build_nonaudio_envelope(audiodata: bytes, msg_type: int = 8) -> bytes:
    """An envelope with an explicit non-AUDIO msg_type (field 2)."""
    return pb_varint(2, msg_type) + pb_len(3, audiodata)


def view_event(
    segment_id: str,
    revision: int,
    is_final: bool,
    text: str,
    status: str,
    translation_text: str | None,
    target_language: str = "ja",
    seq: int | None = None,
    language: str = "en",
) -> str:
    """One meeting-scribe view WS transcript-event line (JSON text frame).

    ``seq`` is the per-meeting monotonic sequence meeting-scribe stamps on a
    final translated segment; omitted (None) when the wire event predates it.
    ``language`` is the top-level source (ASR) language of ``text``, i.e. the
    language actually spoken; it is what the sidecar uses to pin each side to a
    fixed lens slot.
    """
    event: dict = {
        "segment_id": segment_id,
        "revision": revision,
        "is_final": is_final,
        "language": language,
        "text": text,
        "translation": {
            "status": status,
            "text": translation_text,
            "target_language": target_language,
        },
    }
    if seq is not None:
        event["seq"] = seq
    return json.dumps(event)


def meta_event(language_pair: list[str], *, meeting_id: str = "m1", changed: bool = False) -> str:
    """One meeting-scribe view WS control frame carrying the active language pair.

    ``changed=False`` builds the ``meeting_started`` frame broadcast at meeting
    start; ``changed=True`` builds the ``meeting_meta_changed`` frame the admin
    ``set_language_pair`` flow broadcasts mid-meeting. Both carry ``language_pair``
    and reach the sidecar on the same view stream as transcript events.
    """
    return json.dumps(
        {
            "type": "meeting_meta_changed" if changed else "meeting_started",
            "meeting_id": meeting_id,
            "language_pair": language_pair,
        }
    )
