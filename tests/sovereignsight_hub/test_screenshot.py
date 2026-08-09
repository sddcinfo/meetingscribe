"""The autonomous screenshot loop end to end against fakes.

The media session builder needs the inmo driver only on the live path; the fake
session and the screenshot orchestration are hermetic, but ``camera_control``
(which builds the request/ack payloads) imports the driver, so skip without it.
"""

from __future__ import annotations

import pytest

pytest.importorskip("inmo_go3")

from sovereignsight_hub import camera_control
from sovereignsight_hub.image_transfer import IMAGE_TYPE_SCREENSHOT_IDENTIFY, build_image_envelope
from sovereignsight_hub.media_source import FakeMediaSession
from sovereignsight_hub.screenshot import save_image, take_screenshot
from sovereignsight_hub.vision import FakeVisionClient


def _session_with_screenshot(payload: bytes = b"\xff\xd8\xffPIXELS\xff\xd9") -> FakeMediaSession:
    session = FakeMediaSession()
    session.load_image(build_image_envelope(payload, image_type=IMAGE_TYPE_SCREENSHOT_IDENTIFY))
    return session


def test_take_screenshot_saves_acks_and_requests(tmp_path):
    session = _session_with_screenshot()
    result = take_screenshot(session, out_dir=str(tmp_path), receive_deadline_s=1.0)
    assert result.ok
    assert result.acked
    # The request sent first was the SCREENSHOT trigger; the ack was sent after.
    assert session.sent[0] == camera_control.screenshot_request()
    assert session.sent[-1] == camera_control.screenshot_ack()
    # The image landed on disk with the exact bytes.
    saved = tmp_path / result.saved_path.split("/")[-1]
    assert saved.read_bytes() == b"\xff\xd8\xffPIXELS\xff\xd9"


def test_take_screenshot_with_vision(tmp_path):
    session = _session_with_screenshot()
    vision = FakeVisionClient(answer="a translation line on the lens")
    result = take_screenshot(session, out_dir=str(tmp_path), vision=vision)
    assert result.description is not None
    assert result.description.text == "a translation line on the lens"


def test_take_screenshot_no_image_is_not_ok(tmp_path):
    session = FakeMediaSession()  # nothing queued
    result = take_screenshot(session, out_dir=str(tmp_path), receive_deadline_s=0.1)
    assert not result.ok
    assert result.image is None
    assert not result.acked
    # The request still went out even though nothing came back.
    assert session.sent == [camera_control.screenshot_request()]


def test_save_image_writes_file(tmp_path):
    from sovereignsight_hub.image_transfer import IncomingImage

    image = IncomingImage(
        data=b"\xff\xd8\xffXY\xff\xd9", source="screenshot", image_type="screenshot"
    )
    path = save_image(image, str(tmp_path))
    assert path.endswith(".jpg")
    assert (tmp_path / path.split("/")[-1]).read_bytes() == b"\xff\xd8\xffXY\xff\xd9"
