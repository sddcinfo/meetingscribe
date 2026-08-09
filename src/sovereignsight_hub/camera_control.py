"""Camera + screenshot + media-query control-message builders (send side).

Every function returns the raw MessageProto envelope payload (protobuf bytes)
that the inmo driver's transport frames (aa55 + CRC) and sends on the control
channel. This module is the workstream-D sibling of ``messages_ext``: where the
inmo driver already ships a faithful builder we compose it here under a
hub-facing name and document exactly what it does and where it came from in the
decompile, so the hub has one self-contained, cross-checkable camera surface.

DECOMPILE-ONLY, NEEDS HARDWARE VALIDATION. None of these has been sent to a real
GO3 from this hub. The builders are byte-derived from the decompiled
``ProtocolGenerateHelper`` (and are byte-identical to the driver's own, since
they call it), but the device's acceptance and the receive-side transfer are the
hardware spike (README section H).

The screenshot trigger
======================

The load-bearing find for the autonomous display-verification loop: the GO3
console's screenshot button sends a **ControlCommand with type = SCREENSHOT**.
In the decompile that is
``HomeConsoleFragment$initView$1$11.invokeSuspend`` ->
``ProtocolGenerateHelper.controlCommandButton(CommandType.SCREENSHOT)`` (a bare
``ControlCommand{type=SCREENSHOT=18}`` in a CONTROL_COMMAND envelope, no
payload). The glasses answer with an IMAGE message
(``ImageData{imageType=IAMGE_SCREENSHOT_IDENTIFY}``) carrying the framebuffer,
which the app hands to ``ScreenShotProbufProcessManager.pushImage`` and then
acks with ``screenShotAck``. :func:`screenshot_request` builds that trigger and
:func:`screenshot_ack` builds the ack; the receive/reassembly lives in
``image_transfer``.
"""

from __future__ import annotations

from inmo_go3.core import enums as E
from inmo_go3.core import messages

# Re-export the enums a caller drives these builders with, so nothing downstream
# needs to reach into the driver's namespace directly.
CameraCommandType = E.CameraCommandType
FileModuleType = E.FileModuleType
ImageType = E.ImageType

# Friendly camera-page action names -> the ImgManager CameraCommandType the
# glasses expect. Mirrors the inmo `camera page` CLI map, kept here so the hub's
# camera surface is complete on its own.
CAMERA_ACTIONS: dict[str, E.CameraCommandType] = {
    "enter-photo": E.CameraCommandType.ENTER_TAKING_PHOTOS_PAGE,
    "enter-record": E.CameraCommandType.ENTER_RECORDING_PAGE,
    "exit-photo": E.CameraCommandType.EXIT_TAKING_PHOTOS_PAGE,
    "exit-record": E.CameraCommandType.EXIT_RECORDING_PAGE,
    "state": E.CameraCommandType.REQUEST_CAMERA_STATE,
    "shoot": E.CameraCommandType.START_TAKING_PHOTO,
    "record-start": E.CameraCommandType.START_RECORDING,
    "record-stop": E.CameraCommandType.STOP_RECORDING,
}

# Media-kind names -> the FileModuleType a queryAllUnsyncedData asks for.
MEDIA_KINDS: dict[str, E.FileModuleType] = {
    "all": E.FileModuleType.QUERY_ALL_DATA,
    "photos": E.FileModuleType.QUERY_IMAGE_DATA,
    "videos": E.FileModuleType.QUERY_VIDEO_DATA,
    "notes": E.FileModuleType.QUERY_SPEED_NOTE_DATA,
    "records": E.FileModuleType.QUERY_SUPER_RECORD_DATA,
}


def take_photo() -> bytes:
    """AiChat TAKE_PHOTO_COMMAND: fire the assistant "take a picture" command.

    Decompile: ``ProtocolGenerateHelper.aiTakePicture`` (AiChat msgType 13).
    """
    return messages.ai_take_picture()


def take_photo_and_ask(query: str) -> bytes:
    """Take a photo and ask the on-glasses assistant a question about it.

    Decompile: AiChat PHOTO_COMMAND carrying ``AiPhotoCommandInfo.aiPhotoQuestion``.
    """
    return messages.ai_take_picture_and_recognize(query)


def camera_command(command: E.CameraCommandType) -> bytes:
    """ImgManager camera-page control (enter/exit photo/record, shoot, state).

    Decompile: ``ProtocolGenerateHelper.sendCameraCommandType`` (IMG_MANAGER
    envelope). ``START_TAKING_PHOTO`` is the shoot; ``REQUEST_CAMERA_STATE`` asks
    the glasses for the current camera page, answered in ``ImgManager.CameraStateResp``.
    """
    return messages.send_camera_command(command)


def camera_action(action: str) -> bytes:
    """Build a camera command from a friendly action name (see CAMERA_ACTIONS)."""
    try:
        return camera_command(CAMERA_ACTIONS[action])
    except KeyError:
        raise ValueError(
            f"action must be one of {sorted(CAMERA_ACTIONS)}, got {action!r}"
        ) from None


def enter_photo_page() -> bytes:
    """Convenience: open the on-glasses photo page before a shoot."""
    return camera_command(E.CameraCommandType.ENTER_TAKING_PHOTOS_PAGE)


def exit_photo_page() -> bytes:
    """Convenience: leave the photo page after capture."""
    return camera_command(E.CameraCommandType.EXIT_TAKING_PHOTOS_PAGE)


def request_camera_state() -> bytes:
    """Convenience: ask the glasses for the current camera state."""
    return camera_command(E.CameraCommandType.REQUEST_CAMERA_STATE)


def screenshot_request() -> bytes:
    """The screenshot TRIGGER: ControlCommand{type=SCREENSHOT}.

    This is the exact command the GO3 console's screenshot button sends
    (decompile ``controlCommandButton(CommandType.SCREENSHOT)``). It is the
    request half of the autonomous display-verification loop.
    """
    return messages.screenshot_request()


def screenshot_ack() -> bytes:
    """Ack a received screenshot image (ImageData imageType=SCREENSHOT, received).

    Decompile: ``ScreenShotProbufProcessManager.pushImage`` sends
    ``ProtocolGenerateHelper.screenShotAck`` once the image bytes are saved. The
    hub sends this after it has reassembled + written the screenshot, closing the
    loop the way the app does.
    """
    return messages.screenshot_ack()


def query_unsynced_media(kind: str = "all") -> bytes:
    """Enumerate new on-glasses media (queryAllUnsyncedData) for a kind.

    Decompile: MessageState SYNCH=QUERY_SYNCH + UnsyncedFileListRequest{moduleType}.
    A fetcher uses the reply to learn what images/videos/notes exist before
    pulling them over the transfer channel.
    """
    try:
        module = MEDIA_KINDS[kind]
    except KeyError:
        raise ValueError(f"kind must be one of {sorted(MEDIA_KINDS)}, got {kind!r}") from None
    return messages.query_all_unsynced_data(module)


def media_http_server(is_open: bool) -> bytes:
    """Toggle the on-glasses media HTTP server (Wi-Fi fetch path).

    Decompile: ControlCommand MEDIA_HTTP_SERVER_CTRL. This is the alternate,
    Wi-Fi-based media fetch (glasses serve files over HTTP once opened); the
    RFCOMM image transfer this hub reassembles is the no-Wi-Fi path.
    """
    return messages.switch_media_http_server(is_open)
