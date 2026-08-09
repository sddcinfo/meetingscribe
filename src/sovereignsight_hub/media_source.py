"""GO3 media/image transfer sessions: the real driver-backed one and a fake.

A media session sends a control request (screenshot trigger, camera command,
media query) and reads back the transport frames that carry the image, so the
orchestrator can reassemble them into a complete file. This mirrors the split in
``audio_source``: the hardware session is lazy-imported from the inmo driver and
never runs offline or in tests; the fake session replays pre-built fixture frames
so the frame-reassembly + image-extraction path is exercised with no Bluetooth.

CHANNEL NOTE (NEEDS HARDWARE VALIDATION). The control request goes out on the
driver's control channel (ch5, SDP UUID 0x2025). The bulk image transfer may
arrive on that same channel or on the high-speed channel (SDP UUID 0x2030); both
feed the same aa55 frame parser, so the reassembly is identical either way. Which
channel the image actually lands on, and whether a second RFCOMM connection is
needed for the high-speed service, is a spike item (README section H).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Protocol

from .image_transfer import (
    ImageAssembler,
    IncomingImage,
    MediaFrameReassembler,
    iter_completed_images,
)

logger = logging.getLogger(__name__)

# Frame overhead the fake fragmenter mimics from the inmo aa55 framing: default
# MTU 244 minus the 14-byte fixed header/CRC = 230 payload bytes per fragment.
_FAKE_MTU = 244
_FAKE_FIXED = 14
_FAKE_MAX_PAYLOAD = _FAKE_MTU - _FAKE_FIXED


@dataclass
class FakeFrame:
    """A frame-like fixture (matches the inmo ``framing.Frame`` read interface)."""

    packet_id: int
    total_packets: int
    current_packet: int
    payload: bytes


def fragment_payload(
    payload: bytes, packet_id: int, *, max_payload: int = _FAKE_MAX_PAYLOAD
) -> list[FakeFrame]:
    """Split a payload into FakeFrames the way the aa55 transport fragments it.

    One packetId, ascending currentPacket, so :class:`MediaFrameReassembler`
    rejoins them in order. A payload that fits in one fragment yields one frame.
    """
    chunks = [payload[i : i + max_payload] for i in range(0, len(payload), max_payload)] or [b""]
    total = len(chunks)
    return [FakeFrame(packet_id, total, idx, chunk) for idx, chunk in enumerate(chunks)]


class MediaSession(Protocol):
    """A prepared session that sends control requests and reads image frames."""

    def open(self) -> None: ...

    def send(self, payload: bytes) -> None: ...

    def receive_image(self, deadline_s: float) -> IncomingImage | None: ...

    def close(self) -> None: ...


class InmoMediaSession:
    """Real session: bond + connect, send a request, read + reassemble frames.

    HARDWARE PATH, never exercised offline or in tests. Every Bluetooth touch is
    lazy-imported from the inmo driver so importing this module needs no BlueZ.
    ``receive_image`` pumps ch frames through the frame reassembler + image
    assembler until one image completes or ``deadline_s`` elapses.
    """

    def __init__(
        self,
        *,
        mac: str,
        recv_timeout_s: float = 2.0,
        channel: int | None = None,
        session: object | None = None,
    ) -> None:
        self.mac = mac
        self.recv_timeout_s = recv_timeout_s
        # None = the driver's control channel (ch5, SDP 0x2025). Override to read
        # the high-speed transfer channel (SDP 0x2030) if the image lands there;
        # which channel it uses is a hardware-validation item (README section H).
        self.channel = channel
        self._session = session
        self._owns_session = session is None
        self._reassembler = MediaFrameReassembler()
        self._assembler = ImageAssembler()

    def open(self) -> None:
        if self._session is None:
            from inmo_go3.core import transport

            transport.ensure_bond(self.mac)
            if self.channel is None:
                self._session = transport.connect(self.mac)
            else:
                self._session = transport.connect(self.mac, channel=self.channel)
        logger.info(
            "inmo media session open: mac=%s channel=%s (NEEDS HARDWARE VALIDATION)",
            self.mac,
            self.channel if self.channel is not None else "control(default)",
        )

    def send(self, payload: bytes) -> None:
        if self._session is None:
            raise RuntimeError("open() must run before send()")
        self._session.send_payload(payload)

    def _frames(self, deadline_s: float) -> Iterator[object]:
        import time

        deadline = time.monotonic() + deadline_s
        while time.monotonic() < deadline:
            yield from self._session.recv_frames(self.recv_timeout_s)

    def receive_image(self, deadline_s: float) -> IncomingImage | None:
        if self._session is None:
            raise RuntimeError("open() must run before receive_image()")
        for image in iter_completed_images(
            self._frames(deadline_s), reassembler=self._reassembler, assembler=self._assembler
        ):
            return image
        return None

    def close(self) -> None:
        if self._session is not None and self._owns_session:
            self._session.close()
        self._session = None
        logger.info("inmo media session closed")


class FakeMediaSession:
    """Offline session: record sent requests, replay pre-built image frames.

    Used by ``--dry-run`` and tests. Load it with the frames a completed image
    would arrive as (via :func:`fragment_payload`), then ``receive_image``
    reassembles them exactly as the hardware path would.
    """

    def __init__(self, frames: list[FakeFrame] | None = None) -> None:
        self._pending: list[FakeFrame] = list(frames or [])
        self.sent: list[bytes] = []
        self.opened = False
        self._reassembler = MediaFrameReassembler()
        self._assembler = ImageAssembler()

    def load_image(self, envelope: bytes, *, packet_id: int = 1) -> None:
        """Queue an envelope's fragments as if the glasses had sent them."""
        self._pending.extend(fragment_payload(envelope, packet_id))

    def open(self) -> None:
        self.opened = True

    def send(self, payload: bytes) -> None:
        self.sent.append(payload)

    def receive_image(self, deadline_s: float) -> IncomingImage | None:
        frames, self._pending = self._pending, []
        for image in iter_completed_images(
            frames, reassembler=self._reassembler, assembler=self._assembler
        ):
            return image
        return None

    def close(self) -> None:
        self.opened = False
