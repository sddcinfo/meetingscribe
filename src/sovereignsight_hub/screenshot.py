"""Autonomous display-verification loop: request a screenshot, save it, verify.

This is the payoff of workstream D. To confirm what the glasses are actually
showing (a rendered translation line, a menu, an error) without a human looking
through the lens, the hub asks the glasses for a screenshot, reassembles the
returned framebuffer into an image file, acks it, and optionally describes it
with the GB10 VL model. That gives a closed loop the rest of the system can
assert on: "send a line to the lens -> screenshot -> the line is on screen".

The whole path is DECOMPILE-ONLY and NEEDS HARDWARE VALIDATION (README section
H). Offline (``--dry-run`` / tests) it runs against :class:`FakeMediaSession`
with a synthetic screenshot, exercising request -> reassemble -> save -> ack ->
describe end to end with no Bluetooth and no VL service.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path

from . import camera_control
from .config import ScreenshotConfig
from .image_transfer import IMAGE_TYPE_SCREENSHOT_IDENTIFY, IncomingImage, build_image_envelope
from .media_source import FakeMediaSession, InmoMediaSession, MediaSession
from .vision import FakeVisionClient, Gb10VisionClient, VisionClient, VisionResult

logger = logging.getLogger(__name__)

# A tiny synthetic "screenshot" for dry-runs: JPEG SOI/EOI markers around filler
# so media-type sniffing reports image/jpeg and the save path produces a .jpg.
# Not a decodable image, just a wiring stand-in (clearly synthetic).
_FAKE_SCREENSHOT = b"\xff\xd8\xff" + b"SOVEREIGNSIGHT-FAKE-SCREENSHOT" + b"\xff\xd9"


@dataclass
class ScreenshotResult:
    """The outcome of one screenshot request."""

    image: IncomingImage | None
    saved_path: str | None
    acked: bool
    description: VisionResult | None = None

    @property
    def ok(self) -> bool:
        return self.image is not None and self.saved_path is not None


def _timestamped_name(prefix: str, ext: str = "jpg") -> str:
    return f"{prefix}_{int(time.time() * 1000)}.{ext}"


def save_image(image: IncomingImage, out_dir: str, *, prefix: str = "screenshot") -> str:
    """Write a fetched image to ``out_dir`` with a timestamped name; return path."""
    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    ext = (
        "png"
        if image.image_type == "screenshot" and image.data[:8] == b"\x89PNG\r\n\x1a\n"
        else "jpg"
    )
    path = directory / _timestamped_name(prefix, ext)
    path.write_bytes(image.data)
    logger.info("saved %s (%d bytes) -> %s", image.source, len(image.data), path)
    return str(path)


def take_screenshot(
    session: MediaSession,
    *,
    out_dir: str,
    receive_deadline_s: float = 15.0,
    save: bool = True,
    ack: bool = True,
    vision: VisionClient | None = None,
) -> ScreenshotResult:
    """Run one request -> receive -> save -> ack (-> describe) cycle.

    Sends the ControlCommand SCREENSHOT trigger, waits for the reassembled image,
    writes it, sends the screenshot ack (as the app does after ``pushImage``),
    and optionally describes it with the VL client.
    """
    session.open()
    try:
        session.send(camera_control.screenshot_request())
        logger.info("screenshot requested; waiting up to %.1fs for the image", receive_deadline_s)
        image = session.receive_image(receive_deadline_s)
        if image is None:
            logger.warning("no screenshot image arrived before the deadline")
            return ScreenshotResult(image=None, saved_path=None, acked=False)
        saved_path = save_image(image, out_dir) if save else None
        acked = False
        if ack:
            session.send(camera_control.screenshot_ack())
            acked = True
        description = vision.describe(image.data) if vision is not None else None
        return ScreenshotResult(
            image=image, saved_path=saved_path, acked=acked, description=description
        )
    finally:
        session.close()


def build_vision_client(
    *, dry_run: bool, vl_url: str, vl_model: str, request_timeout_s: float = 60.0
) -> VisionClient:
    """Wire the VL client for the active mode (real GB10 service vs fake)."""
    if dry_run:
        return FakeVisionClient()
    return Gb10VisionClient(vl_url=vl_url, model=vl_model, request_timeout_s=request_timeout_s)


def build_screenshot_session(cfg: ScreenshotConfig, *, mac: str | None = None) -> MediaSession:
    """Wire a media session for the active mode (real hardware vs dry-run).

    The dry-run session is preloaded with a synthetic screenshot so the offline
    request/receive/save path completes without hardware.
    """
    if cfg.dry_run:
        session = FakeMediaSession()
        session.load_image(
            build_image_envelope(_FAKE_SCREENSHOT, image_type=IMAGE_TYPE_SCREENSHOT_IDENTIFY)
        )
        return session
    if mac is None:
        raise ValueError("a target MAC is required for a live (non-dry-run) screenshot session")
    return InmoMediaSession(mac=mac, recv_timeout_s=cfg.recv_timeout_s)
