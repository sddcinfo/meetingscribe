"""Camera / screenshot / media control builders, against the inmo driver.

Requires the inmo driver (skipped if unavailable): the builders compose the
driver's own producers, so these lock the composition and, above all, pin the
exact screenshot-trigger command bytes.
"""

from __future__ import annotations

import pytest

pytest.importorskip("inmo_go3")

from inmo_go3.core import enums, messages
from sovereignsight_hub import camera_control


def test_screenshot_trigger_is_control_command_screenshot():
    # THE screenshot trigger: ControlCommand{type=SCREENSHOT=18} in a
    # CONTROL_COMMAND envelope. Wire form, byte-for-byte:
    #   10 02   MSG_TYPE(2) = CONTROL_COMMAND(2)
    #   2a 02   COMMAND(5), length 2
    #   08 12   ControlCommand.type(1) = 18 (SCREENSHOT)
    assert camera_control.screenshot_request() == bytes.fromhex("10022a020812")
    # And it is exactly what the driver builds for the same command.
    assert camera_control.screenshot_request() == messages.screenshot_request()


def test_screenshot_ack_matches_driver():
    assert camera_control.screenshot_ack() == messages.screenshot_ack()


def test_take_photo_matches_driver():
    assert camera_control.take_photo() == messages.ai_take_picture()


def test_take_photo_and_ask_matches_driver():
    assert camera_control.take_photo_and_ask(
        "what is this?"
    ) == messages.ai_take_picture_and_recognize("what is this?")


def test_camera_command_start_taking_photo():
    assert camera_control.camera_command(
        enums.CameraCommandType.START_TAKING_PHOTO
    ) == messages.send_camera_command(enums.CameraCommandType.START_TAKING_PHOTO)


def test_camera_action_map_covers_all_pages():
    for action, cmd in camera_control.CAMERA_ACTIONS.items():
        assert camera_control.camera_action(action) == messages.send_camera_command(cmd)


def test_camera_action_rejects_unknown():
    with pytest.raises(ValueError):
        camera_control.camera_action("zoom")


def test_query_unsynced_media_kinds():
    for kind, module in camera_control.MEDIA_KINDS.items():
        assert camera_control.query_unsynced_media(kind) == messages.query_all_unsynced_data(module)


def test_query_unsynced_media_rejects_unknown():
    with pytest.raises(ValueError):
        camera_control.query_unsynced_media("holograms")


def test_media_http_server_toggle():
    assert camera_control.media_http_server(True) == messages.switch_media_http_server(True)
    assert camera_control.media_http_server(False) == messages.switch_media_http_server(False)
