"""Message builders ported from the decompiled ProtocolGenerateHelper.

Each function returns the protobuf envelope payload (MessageProto.Message) as
raw bytes. Framing (aa55 + CRC) is applied separately by the transport. Fields
are emitted in ascending field-number order with proto3 omit-default semantics
(a zero / empty / default value is left off the wire), which is exactly what
the app's protobuf-lite runtime does. That makes the bind and translation
payloads byte-identical to the hardware-validated reference scripts.

Only a subset of these is wired to CLI commands today; the rest are faithful
ports of the remaining producers so the surface is complete. The manifest
(spec/manifest.json) records which are hardware-validated and which are not.
"""

from __future__ import annotations

import time

from . import enums as E
from .protobuf import Writer, parse_fields

# ProtocolGenerateHelper.MESSAGE_PROTO_VERSION: the envelope version the GO3
# producers stamp on the messages that carry one (e.g. the system-time sync).
MESSAGE_PROTO_VERSION = 1000004


def _envelope(msg_type: E.MessageType, field: int, submessage: bytes, *, version: int | None = None) -> bytes:
    w = Writer()
    if version is not None:
        w.varint(E.EnvelopeField.VERSION, version)
    w.varint(E.EnvelopeField.MSG_TYPE, int(msg_type))
    w.message(field, submessage)
    return w.to_bytes()


# ── BleConnectBind (bind / unbind / query) ──────────────────────────────────

def ble_connect_bind(bind_type: E.BleConnectBindType, *, user_account: str | None = None, is_back_to_link: bool = False) -> bytes:
    sub = Writer()
    if int(bind_type):  # QUERY_BIND_STATE=0 is the default and is omitted (proto3)
        sub.varint(E.BleConnectBindField.MSG_TYPE, int(bind_type))
    if user_account:
        sub.string(E.BleConnectBindField.USERACCOUNT, user_account)
    if bind_type == E.BleConnectBindType.BACK_LINK and is_back_to_link:
        sub.bool(E.BleConnectBindField.IS_BACK_TO_LINK, True)
    return _envelope(E.MessageType.BLE_CONNECT_BIND, E.EnvelopeField.BLE_CONNECT_BIND, sub.to_bytes())


def bind_userdata(user_account: str | None = None) -> bytes:
    """The app-level bind: BleConnectBind{BIND_USERDATA} with a numeric account.

    The GO3 refuses an EMPTY account (it answers isBound=false, errorCode=4 and
    stays unbound), so callers must pass a stable non-empty numeric id, the way
    the official app sends the logged-in user id. transport.establish runs the
    full bind + query + classify handshake around this.
    """
    return ble_connect_bind(E.BleConnectBindType.BIND_USERDATA, user_account=user_account)


def query_bind_state() -> bytes:
    return ble_connect_bind(E.BleConnectBindType.QUERY_BIND_STATE)


def unbind() -> bytes:
    return ble_connect_bind(E.BleConnectBindType.UNBIND)


def glass_unbind_response() -> bytes:
    status = Writer().varint(3, 2).to_bytes()  # BleBindStatusResponse.errorCode(3)=2
    sub = (
        Writer()
        .varint(E.BleConnectBindField.MSG_TYPE, int(E.BleConnectBindType.UNBIND))
        .message(E.BleConnectBindField.BIND_STATUS, status)
        .to_bytes()
    )
    return _envelope(E.MessageType.BLE_CONNECT_BIND, E.EnvelopeField.BLE_CONNECT_BIND, sub)


def parse_bind_status(payload: bytes) -> dict | None:
    """Decode a BleConnectBind reply into its BindStatusResponse fields.

    Ported from the iOS GO3BindStatusResponse.decode: the envelope carries a
    BleConnectBind submessage (field 27); its bindStatus submessage (field 4)
    holds isBound(1), boundUserId(2), errorCode(3). Returns None when the payload
    is not a BleConnectBind reply, so a caller can scan a batch of frames for the
    one that is.
    """
    sub = _field(parse_fields(payload), int(E.EnvelopeField.BLE_CONNECT_BIND))
    if not isinstance(sub, (bytes, bytearray)):
        return None
    inner = parse_fields(bytes(sub))
    msg_type = _field(inner, int(E.BleConnectBindField.MSG_TYPE))
    status = _field(inner, int(E.BleConnectBindField.BIND_STATUS))
    is_bound = False
    bound_user_id: bytes | None = None
    error_code = 0
    if isinstance(status, (bytes, bytearray)):
        sf = parse_fields(bytes(status))
        is_bound = bool(_field(sf, 1) or 0)
        owner = _field(sf, 2)
        bound_user_id = bytes(owner) if isinstance(owner, (bytes, bytearray)) else None
        error_code = int(_field(sf, 3) or 0)
    return {
        "msg_type": int(msg_type) if isinstance(msg_type, int) else None,
        "is_bound": is_bound,
        "bound_user_id": bound_user_id,
        "error_code": error_code,
    }


def classify_bind(query: dict) -> str:
    """Classify a bind outcome from the fresh query reply (iOS classifyBind port).

    Derive SOLELY from the query reply, never the echo of our own bind write.
    ``bound`` when the glasses report they are bound (to us); ``not_bound`` for a
    clean free device; a refusal signal (a nonzero errorCode or an unexpected
    non-empty owner id) is ``ambiguous``, a retryable state, never a permanent
    bound-elsewhere latch.
    """
    if query.get("is_bound"):
        return "bound"
    refusal = int(query.get("error_code") or 0) != 0 or bool(query.get("bound_user_id"))
    return "ambiguous" if refusal else "not_bound"


# ── TranslationMaster (the meeting-scribe display path) ──────────────────────

def translation_setting(
    source_language: str,
    target_language: str,
    *,
    mode: E.TranslationModeType = E.TranslationModeType.SIMULTANEOUS,
    captions: E.GlassesCaptions = E.GlassesCaptions.ALL_DISPLAY,
    online: bool = True,
    self_sound: E.TranslateSelfSound = E.TranslateSelfSound.NOT,
) -> bytes:
    ts = Writer()
    if int(mode):
        ts.varint(E.TranslationSettingField.MODE_TYPE, int(mode))
    ts.string(E.TranslationSettingField.SOURCE_LANGUAGE, source_language)
    ts.string(E.TranslationSettingField.TARGET_LANGUAGE, target_language)
    if int(captions):
        ts.varint(E.TranslationSettingField.GLASSES_CAPTIONS, int(captions))
    if int(self_sound):
        ts.varint(E.TranslationSettingField.TRANSLATE_SELF_SOUND, int(self_sound))
    if online:
        ts.varint(E.TranslationSettingField.IS_ONLINE_TRANSLATE, 1)
    tm = Writer().message(E.TranslationMasterField.SETTING, ts.to_bytes()).to_bytes()
    return _envelope(E.MessageType.TRANSLATION_MASTER, E.EnvelopeField.TRANSLATE, tm)


def translation_text(
    original: str | None,
    translation: str | None,
    *,
    role: E.TranslationRole = E.TranslationRole.PHONE,
    is_finished: bool = True,
    user_separation: bool = False,
    is_asr_finished: bool = False,
    is_translation_finished: bool = False,
) -> bytes:
    tc = Writer()
    if original is not None:
        tc.string(E.TranslationTextField.ORIGINAL_TEXT, original)
    if translation is not None:
        tc.string(E.TranslationTextField.TRANSLATION_TEXT, translation)
    if int(role):
        tc.varint(E.TranslationTextField.ROLE, int(role))
    if user_separation:
        tc.varint(E.TranslationTextField.USER_SEPARATION, 1)
        if is_asr_finished:
            tc.varint(E.TranslationTextField.IS_ASR_FINISHED, 1)
        if is_translation_finished:
            tc.varint(E.TranslationTextField.IS_TRANSLATION_FINISHED, 1)
    elif is_finished:
        tc.varint(E.TranslationTextField.IS_FINISHED, 1)
    tm = (
        Writer()
        .varint(E.TranslationMasterField.MSG_TYPE, int(E.TranslationMessageType.TRANSLATION_TEXT_CONTENT))
        .message(E.TranslationMasterField.TEXT_CONTENT, tc.to_bytes())
        .to_bytes()
    )
    return _envelope(E.MessageType.TRANSLATION_MASTER, E.EnvelopeField.TRANSLATE, tm)


def translation_error(error_code: int) -> bytes:
    err = Writer().varint(1, error_code).to_bytes()
    tm = (
        Writer()
        .varint(E.TranslationMasterField.MSG_TYPE, int(E.TranslationMessageType.TRANSLATION_ERROR))
        .message(E.TranslationMasterField.TRANSLATION_ERROR, err)
        .to_bytes()
    )
    return _envelope(E.MessageType.TRANSLATION_MASTER, E.EnvelopeField.TRANSLATE, tm)


def translation_save_notify(is_save_success: bool) -> bytes:
    save = Writer().bool(1, is_save_success).to_bytes()
    tm = (
        Writer()
        .varint(E.TranslationMasterField.MSG_TYPE, int(E.TranslationMessageType.TRANSLATION_SAVE))
        .message(E.TranslationMasterField.TRANSLATION_SAVE, save)
        .to_bytes()
    )
    return _envelope(E.MessageType.TRANSLATION_MASTER, E.EnvelopeField.TRANSLATE, tm)


def tts_processing_notice(msg_type: E.TranslationMessageType) -> bytes:
    tm = Writer().varint(E.TranslationMasterField.MSG_TYPE, int(msg_type)).to_bytes()
    return _envelope(E.MessageType.TRANSLATION_MASTER, E.EnvelopeField.TRANSLATE, tm)


# ── AiChat (switch-to-app, assistant, TTS, capture) ─────────────────────────

def _aichat(msg_type: E.AiChatMessageType, *fields: bytes) -> bytes:
    sub = Writer()
    if int(msg_type):  # AiChat_COMMAND=0 is the default and is omitted (proto3)
        sub.varint(E.AiChatField.MSG_TYPE, int(msg_type))
    for f in fields:
        sub.raw(f)
    return _envelope(E.MessageType.AI_ASSISTANT, E.EnvelopeField.AICHAT, sub.to_bytes())


def ai_switch_application(app_type: E.AiSwitchApplicationType, oc_type: E.AiOpenOrCloseType) -> bytes:
    inner = Writer()
    if int(app_type):
        inner.varint(E.AiSwitchApplicationField.AI_MSG_TYPE, int(app_type))
    if int(oc_type):
        inner.varint(E.AiSwitchApplicationField.AI_OPEN_OR_CLOSE_TYPE, int(oc_type))
    field = Writer().message(E.AiChatField.SWITCH_APP, inner.to_bytes()).to_bytes()
    return _aichat(E.AiChatMessageType.SWITCH_APP, field)


def switch_translation_open(mode: E.TranslationModeType = E.TranslationModeType.SIMULTANEOUS) -> bytes:
    """Validated: open the on-glasses translation app (SIMULTANEOUS or DIALOGUE)."""
    app = (
        E.AiSwitchApplicationType.TRANSLATION_MASTER_SIMULTANEOUS
        if mode == E.TranslationModeType.SIMULTANEOUS
        else E.AiSwitchApplicationType.TRANSLATION_MASTER_DIALOGUE
    )
    return ai_switch_application(app, E.AiOpenOrCloseType.OPEN)


def switch_translation_close(mode: E.TranslationModeType = E.TranslationModeType.SIMULTANEOUS) -> bytes:
    app = (
        E.AiSwitchApplicationType.TRANSLATION_MASTER_SIMULTANEOUS
        if mode == E.TranslationModeType.SIMULTANEOUS
        else E.AiSwitchApplicationType.TRANSLATION_MASTER_DIALOGUE
    )
    return ai_switch_application(app, E.AiOpenOrCloseType.CLOSE)


def ai_take_picture() -> bytes:
    return _aichat(E.AiChatMessageType.TAKE_PHOTO_COMMAND)


def ai_take_picture_and_recognize(query: str) -> bytes:
    info = Writer().string(1, query).to_bytes()  # AiPhotoCommandInfo.aiPhotoQuestion(1)
    field = Writer().message(E.AiChatField.PHOTO_COMMAND, info).to_bytes()  # AiChat.aiPhotoCommand(6)
    return _aichat(E.AiChatMessageType.PHOTO_COMMAND, field)


def ai_start_recording() -> bytes:
    return _aichat(E.AiChatMessageType.START_RECORDING_COMMAND)


def ai_tts_mute(mute: bool) -> bytes:
    cmd = E.AiChatCommand.MUTE_TTS if mute else E.AiChatCommand.OPEN_TTS
    field = Writer().varint(E.AiChatField.CHAT_COMMAND, int(cmd)).to_bytes()
    return _aichat(E.AiChatMessageType.COMMAND, field)


def ai_tts_state(is_ttsing: bool) -> bytes:
    info = Writer().bool(1, is_ttsing).to_bytes()  # AiTTsStateInfo.aiIsTtsing(1)
    field = Writer().message(E.AiChatField.TTS_STATE, info).to_bytes()
    return _aichat(E.AiChatMessageType.TTS_STATE, field)


def ai_volume_control(volume: int) -> bytes:
    info = Writer().varint(1, volume).to_bytes()  # AiCommandVolume.aiVolume(1)
    field = Writer().message(E.AiChatField.VOLUME, info).to_bytes()
    return _aichat(E.AiChatMessageType.VOLUME_CTRL, field)


def ai_brightness_control(brightness: int) -> bytes:
    info = Writer().varint(1, brightness).to_bytes()  # AiCommandBrightness.aiBrightness(1)
    field = Writer().message(E.AiChatField.BRIGHTNESS, info).to_bytes()
    return _aichat(E.AiChatMessageType.BRIGHTNESS_CTRL, field)


def ai_do_not_disturb(enabled: bool) -> bytes:
    info = Writer().varint(1, 1 if enabled else 0).to_bytes()
    field = Writer().message(E.AiChatField.DO_NOT_DISTURB_MODE, info).to_bytes()
    return _aichat(E.AiChatMessageType.DO_NOT_DISTURB_MODE, field)


def ai_call_control(action: int) -> bytes:
    info = Writer().varint(1, action).to_bytes()  # AiCommandCallCtrl.aiCallCtrl(1)
    field = Writer().message(E.AiChatField.CALL_CTRL, info).to_bytes()
    return _aichat(E.AiChatMessageType.CALL_CTRL, field)


def ai_shutdown_control(action: int) -> bytes:
    info = Writer().varint(1, action).to_bytes()  # AiCommandShutdown.aiShutdown(1)
    field = Writer().message(E.AiChatField.SHUTDOWN, info).to_bytes()
    return _aichat(E.AiChatMessageType.SHUTDOWN, field)


def ai_asr_message(asr_text: str, is_finish: bool) -> bytes:
    content = Writer().string(1, asr_text)  # AsrContent.content(1)
    if is_finish:
        content.bool(2, True)  # AsrContent.isfinish(2)
    field = Writer().message(E.AiChatField.ASR_CONTENT, content.to_bytes()).to_bytes()
    return _aichat(E.AiChatMessageType.ASR, field)


def ai_picture_ack_received() -> bytes:
    info = Writer().bool(3, True).to_bytes()  # AiPhotoQuestionInfo.aiPhotoIsReceived(3)
    field = Writer().message(E.AiChatField.PHOTO_QUESTION, info).to_bytes()
    return _aichat(E.AiChatMessageType.PHOTO_QUESTION, field)


# ── ControlCommand (brightness, volume, buttons, device info reqs) ──────────

def _control(command_type: E.CommandType, *fields: bytes) -> bytes:
    sub = Writer().varint(E.ControlCommandField.TYPE, int(command_type))
    for f in fields:
        sub.raw(f)
    return _envelope(E.MessageType.CONTROL_COMMAND, E.EnvelopeField.COMMAND, sub.to_bytes())


def control_brightness(brightness: int) -> bytes:
    inner = Writer().varint(1, brightness).to_bytes()  # CommandBrightness.brightness(1)
    field = Writer().message(E.ControlCommandField.BRIGHTNESS, inner).to_bytes()
    return _control(E.CommandType.BRIGHTNESS_CTRL, field)


def control_volume(volume: int) -> bytes:
    inner = Writer().varint(1, volume).to_bytes()  # CommandVolume.volume(1)
    field = Writer().message(E.ControlCommandField.VOLUME_SET, inner).to_bytes()
    return _control(E.CommandType.VOLUME_CTRL, field)


def control_button(command_type: E.CommandType) -> bytes:
    """A bare ControlCommand{type} with no payload (e.g. SCREENSHOT, GET_* reqs)."""
    return _control(command_type)


def send_device_info_req(info_type: E.CommandType) -> bytes:
    return _control(info_type)


def get_ble_device_sn() -> bytes:
    field = Writer().message(E.ControlCommandField.GETSN, b"").to_bytes()  # CommandGetSn empty
    return _control(E.CommandType.GET_SN, field)


def control_set_control_ui_state(active: bool) -> bytes:
    inner = Writer().bool(1, active).to_bytes()  # ControlUIState.active(1)
    field = Writer().message(E.ControlCommandField.CONTROL_UI_STATE, inner).to_bytes()
    return _control(E.CommandType.SET_CONTROL_UI_STATE, field)


def switch_media_http_server(is_open: bool) -> bytes:
    inner = Writer().bool(1, is_open).to_bytes()  # CommandMediaHttpServer.isOpen(1)
    field = Writer().message(E.ControlCommandField.MEDIA_HTTP_SERVER, inner).to_bytes()
    return _control(E.CommandType.MEDIA_HTTP_SERVER_CTRL, field)


def screenshot_request() -> bytes:
    return _control(E.CommandType.SCREENSHOT)


# ── Image (screenshot ack) ──────────────────────────────────────────────────

def screenshot_ack() -> bytes:
    # ImageData.imageType(5)=IAMGE_SCREENSHOT_IDENTIFY(2), imageIsReceived(6)=true,
    # matching ProtocolGenerateHelper.screenShotAck (both fields set).
    sub = (
        Writer()
        .varint(E.ImageDataField.IMAGE_TYPE, int(E.ImageType.IAMGE_SCREENSHOT_IDENTIFY))
        .bool(E.ImageDataField.IMAGE_IS_RECEIVED, True)
        .to_bytes()
    )
    return _envelope(E.MessageType.IMAGE, E.EnvelopeField.IMAGE, sub)


# ── GlassesSettings (brightness/volume live under ControlCommand; these are
#    the persistent glasses-settings) ─────────────────────────────────────────

def _glasses_settings(msg_type: E.GlassesSettingsMessageType, *fields: bytes, version: int | None = None) -> bytes:
    sub = Writer().varint(E.GlassesSettingsField.MSG_TYPE, int(msg_type))
    for f in fields:
        sub.raw(f)
    return _envelope(
        E.MessageType.GLASSES_SETTINGS, E.EnvelopeField.GLASSES_SETTINGS, sub.to_bytes(), version=version
    )


def change_glasses_name(new_name: str) -> bytes:
    inner = Writer().string(1, new_name).to_bytes()  # GlassesNameChange.glassesName(1)
    field = Writer().message(E.GlassesSettingsField.GLASSES_NAME_CHANGE, inner).to_bytes()
    return _glasses_settings(E.GlassesSettingsMessageType.CHANGE_GLASSES_NAME, field)


def set_font_size(font_size: int) -> bytes:
    inner = Writer().varint(1, font_size).to_bytes()  # SystemFontSize.fontSize(1)
    field = Writer().message(E.GlassesSettingsField.SYSTEM_FONT_SIZE, inner).to_bytes()
    return _glasses_settings(E.GlassesSettingsMessageType.SYSTEM_FONT_SIZE, field)


def set_system_language(language: E.Language) -> bytes:
    inner = Writer()
    if int(language):
        inner.varint(1, int(language))  # SystemLanguage.language(1)
    field = Writer().message(E.GlassesSettingsField.SYSTEM_LANGUAGE, inner.to_bytes()).to_bytes()
    return _glasses_settings(E.GlassesSettingsMessageType.SYSTEM_LANGUAGE, field)


# AutomaticallyTurnOffScreen.time holds a ScreenOffTime enum index, not seconds.
# This maps each GO3 option to the seconds it represents (for CLI display only).
SCREEN_OFF_SECONDS = {
    E.ScreenOffTime.TIME_15_SECONDS: 15,
    E.ScreenOffTime.TIME_30_SECONDS: 30,
    E.ScreenOffTime.TIME_2_MINUTES: 120,
    E.ScreenOffTime.TIME_5_MINUTES: 300,
    E.ScreenOffTime.TIME_1_HOUR: 3600,
}


def set_automatically_turn_off_screen(time: E.ScreenOffTime | int) -> bytes:
    """Set the auto screen-off timeout.

    `time` is a ScreenOffTime enum index (0..4), NOT a raw seconds value: the
    AutomaticallyTurnOffScreen.time field carries the enum. Verified on hardware,
    5 minutes is TIME_5_MINUTES=3; sending 300 is out of range and is ignored.
    """
    inner = Writer()
    if int(time):
        inner.varint(1, int(time))  # AutomaticallyTurnOffScreen.time(1) = ScreenOffTime
    field = Writer().message(E.GlassesSettingsField.AUTOMATICALLY_TURN_OFF_SCREEN, inner.to_bytes()).to_bytes()
    return _glasses_settings(E.GlassesSettingsMessageType.AUTOMATICALLY_TURN_OFF_SCREEN, field)


def set_long_press_go_key(app: int) -> bytes:
    inner = Writer()
    if app:
        inner.varint(1, app)  # AppFunctions.app(1)
    # setLongPressGoKey packs AppFunctions into the appFunctions carrier (field 4),
    # not the appShowSetting field.
    field = Writer().message(4, inner.to_bytes()).to_bytes()
    return _glasses_settings(E.GlassesSettingsMessageType.LONG_PRESS_GO_KEY, field)


def set_app_show(app: int, show: int) -> bytes:
    functions = Writer().varint(1, app).to_bytes()  # AppFunctions.app(1)
    inner = Writer().message(1, functions)  # AppShowSetting.appFunctions(1)
    if show:
        inner.varint(2, show)  # AppShowSetting.isShow(2)
    field = Writer().message(E.GlassesSettingsField.APP_SHOW_SETTING, inner.to_bytes()).to_bytes()
    return _glasses_settings(E.GlassesSettingsMessageType.APP_SHOW_SETTING, field)


def send_system_time(timestamp_ms: int, tz_offset: int) -> bytes:
    inner = Writer()
    inner.varint(4, timestamp_ms)  # SystemTime.timestamp(4)
    if tz_offset:
        inner.varint(5, tz_offset)  # SystemTime.timeZoneOffset(5)
    field = Writer().message(E.GlassesSettingsField.SYNCHRONIZE, inner.to_bytes()).to_bytes()
    return _glasses_settings(E.GlassesSettingsMessageType.SYSTEM_TIME, field, version=MESSAGE_PROTO_VERSION)


def glasses_settings_toggle(msg_type: E.GlassesSettingsMessageType, is_open: int) -> bytes:
    """GlassesSettings{msgType, isOpen} for the simple on/off settings.

    Backs wear-detection, do-not-disturb, voice-wake, indicator-light, etc.
    """
    inner = Writer()
    if is_open:
        inner.varint(E.GlassesSettingsField.IS_OPEN, is_open)
    return _glasses_settings(msg_type, inner.to_bytes())


def show_glasses_operation_guide() -> bytes:
    return _glasses_settings(E.GlassesSettingsMessageType.SHOW_OPERATING_INSTRUCTIONS)


def factory_reset() -> bytes:
    return glasses_settings_toggle(E.GlassesSettingsMessageType.RESETFACTORY_SETTING, 1)


# ── ImgManager (camera page control) ────────────────────────────────────────

def send_camera_command(command_type: E.CameraCommandType) -> bytes:
    # ImgManager msgType CAMERA_COMMAND_TYPE=0 is the default and is omitted (proto3).
    sub = Writer()
    if int(command_type):
        sub.varint(E.ImgManagerField.CAMERA_COMMAND_TYPE, int(command_type))
    return _envelope(E.MessageType.IMG_MANAGER, E.EnvelopeField.IMG_MANAGER, sub.to_bytes())


# ── MessageState (wifi control, data-sync queries) ──────────────────────────

def glass_wifi_control(status: E.WifiStatus) -> bytes:
    inner = Writer()
    if int(status):
        inner.varint(E.WifiControlField.WIFI_STATUS, int(status))
    field = Writer().message(E.MessageStateField.WIFI_CONTROL, inner.to_bytes()).to_bytes()
    return _envelope(E.MessageType.OTHER_CONTROL_COMMANDS, E.EnvelopeField.STATUS, field)


def glass_wifi_data(ssid: str, pwd: str) -> bytes:
    """EXPERIMENTAL, hardware-test-only: build a WifiData probe (MessageState.wifi_data=4).

    The app only ever RECEIVES WifiData (glasses to phone, carrying the
    glasses' own SoftAP media-transfer credentials); it is never sent
    phone-to-glasses, so firmware acceptance of this direction is unproven.
    """
    inner = Writer().string(E.WifiDataField.SSID, ssid).string(E.WifiDataField.PWD, pwd).to_bytes()
    field = Writer().message(E.MessageStateField.WIFI_DATA, inner).to_bytes()
    return _envelope(E.MessageType.OTHER_CONTROL_COMMANDS, E.EnvelopeField.STATUS, field)


def query_all_unsynced_data(module_type: E.FileModuleType) -> bytes:
    req = Writer()
    if int(module_type):
        req.varint(E.UnsyncedFileListRequestField.MODULE_TYPE, int(module_type))
    sub = Writer().varint(E.MessageStateField.SYNCH, int(E.Synchronous.QUERY_SYNCH))
    sub.message(E.MessageStateField.UNSYNCED_FILE_LIST_REQUEST, req.to_bytes())
    return _envelope(E.MessageType.OTHER_CONTROL_COMMANDS, E.EnvelopeField.STATUS, sub.to_bytes())


def parse_wifi_data(payload: bytes) -> dict | None:
    """Decode a received WifiData envelope (MessageState.wifi_data=4) into a dict.

    Returns None when the envelope carries no MessageState.wifi_data submessage.
    ``ssid``/``pwd`` are decoded permissively (never raise on malformed UTF-8)
    since this walks untrusted glasses/firmware-probe input, not our own output.
    """
    status = _field(parse_fields(payload), int(E.EnvelopeField.STATUS))
    if not isinstance(status, (bytes, bytearray)):
        return None
    state = parse_fields(bytes(status))
    wifi_data = _field(state, int(E.MessageStateField.WIFI_DATA))
    if not isinstance(wifi_data, (bytes, bytearray)):
        return None
    fields = parse_fields(bytes(wifi_data))
    ssid = bytes(_field(fields, int(E.WifiDataField.SSID)) or b"").decode("utf-8", "replace")
    pwd = bytes(_field(fields, int(E.WifiDataField.PWD)) or b"").decode("utf-8", "replace")
    total_count = _field(fields, int(E.WifiDataField.TOTAL_COUNT))
    return {"ssid": ssid, "pwd": pwd, "total_count": int(total_count) if total_count is not None else None}


def redact_wifi_data(data: dict) -> dict:
    """Return a copy of a parse_wifi_data() dict safe to log/print/repr.

    The raw dict from parse_wifi_data stays the only place the credentials are
    readable; callers must pass everything that reaches a log line or repr
    through this first. pwd is fully masked, ssid keeps only its first
    character (e.g. "D***") so a log is still useful for correlating events.
    """
    redacted = dict(data)
    ssid = redacted.get("ssid") or ""
    redacted["ssid"] = f"{ssid[0]}***" if ssid else "***"
    if "pwd" in redacted:
        redacted["pwd"] = "***"
    return redacted


def receive_softap_credentials(session, timeout: float = 8.0) -> dict | None:
    """Poll an already-open Session for a WifiData frame until timeout elapses.

    Read-only: calls only session.recv_frames (never opens/closes/sends), so it
    composes with whatever connection lifecycle the caller already owns.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for frame in session.recv_frames(min(0.5, max(0.0, deadline - time.monotonic()))):
            data = parse_wifi_data(frame.payload)
            if data is not None:
                return data
    return None


# ── SpeechInscription (teleprompter) ────────────────────────────────────────

def _speech(msg_type: E.SpeechInscriptionMessageType, *fields: bytes) -> bytes:
    sub = Writer()
    if int(msg_type):
        sub.varint(E.SpeechInscriptionField.MSG_TYPE, int(msg_type))
    for f in fields:
        sub.raw(f)
    return _envelope(E.MessageType.SPEECH_INSCRIPTION, E.EnvelopeField.SPEECH_INSCRIPTION, sub.to_bytes())


def start_prompt_sync_file(file_name: str, content: str, content_md5: str) -> bytes:
    inner = (
        Writer()
        .string(E.UpdatePromptDocumentField.FILENAME, file_name)
        .string(E.UpdatePromptDocumentField.FILE_CONTENT, content + "\n")
        .string(E.UpdatePromptDocumentField.FILE_CONTENT_MD5, content_md5)
        .to_bytes()
    )
    field = Writer().message(E.SpeechInscriptionField.UPLOAD_PROMPT_DOCUMENT, inner).to_bytes()
    return _speech(E.SpeechInscriptionMessageType.UPLOAD_PROMPT_DOCUMENT_REQ_TYPE, field)


def start_speech_prompter(prompt_id: int, support_language_turn: bool, special_file: bool) -> bytes:
    inner = Writer()
    if prompt_id == 0:
        inner.bool(E.StartPromptReqField.IS_PROMPT_DEFAULT, True)
    if support_language_turn:
        inner.bool(E.StartPromptReqField.IS_SUPPORT_LANGUAGE_TURN_PAGE, True)
    inner.bool(E.StartPromptReqField.IS_SUPPORT_LANGUAGE_TURN_PAGE_FUNC, True)
    if special_file:
        inner.bool(E.StartPromptReqField.IS_SPECIAL_FILE, True)
    field = Writer().message(E.SpeechInscriptionField.START_PROMPT_REQ, inner.to_bytes()).to_bytes()
    return _speech(E.SpeechInscriptionMessageType.START_PROMPT_REQ, field)


def send_prompt_command(command_type: E.PromptCommandType) -> bytes:
    field = Writer()
    if int(command_type):
        field.varint(E.SpeechInscriptionField.PROMPT_COMMAND_TYPE, int(command_type))
    return _speech(E.SpeechInscriptionMessageType.PROMPT_COMMANDS_TYPE, field.to_bytes())


def update_page_turning_mode(auto: bool) -> bytes:
    inner = Writer().varint(E.UpdatePageTurningModeField.IS_TURN_PAGE_AUTO, 1 if auto else 0).to_bytes()
    field = Writer().message(E.SpeechInscriptionField.UPDATE_PAGE_TURNING_MODE, inner).to_bytes()
    return _speech(E.SpeechInscriptionMessageType.UPDATE_PAGE_TURNING_MODE_TYPE, field)


def update_prompt_progress(line: int) -> bytes:
    inner = Writer()
    if line:
        inner.varint(E.SpeechProgressSyncField.LINE, line)
    field = Writer().message(E.SpeechInscriptionField.SPEECH_PROGRESS_SYNC, inner.to_bytes()).to_bytes()
    return _speech(E.SpeechInscriptionMessageType.SPEECH_PROGRESS_SYNC, field)


def get_ring_gokey_turning(enabled: bool) -> bytes:
    inner = Writer().bool(E.UpdateRingGoKeyTurnPageModeField.IS_RING_GO_KEY_TURN_PAGE, enabled).to_bytes()
    field = Writer().message(E.SpeechInscriptionField.UPDATE_RING_GO_KEY_TURN_PAGE_MODE, inner).to_bytes()
    return _speech(E.SpeechInscriptionMessageType.RING_GO_KEY_TURN_PAGE_MODE, field)


def send_file_transfer_timeout() -> bytes:
    return _speech(E.SpeechInscriptionMessageType.FILE_TRANSFER_TIMEOUT)


# ── ScenicGuide ─────────────────────────────────────────────────────────────

def _scenic(msg_type: int, *fields: bytes) -> bytes:
    sub = Writer()
    if msg_type:
        sub.varint(1, msg_type)  # ScenicGuide.msgType(1)
    for f in fields:
        sub.raw(f)
    return _envelope(E.MessageType.SCENIC_GUIDE, E.EnvelopeField.SCENIC_GUIDE, sub.to_bytes())


def send_scenic_location(location_name: str) -> bytes:
    inner = Writer().string(1, location_name).to_bytes()  # ScenicLocation.locName(1)
    field = Writer().message(2, inner).to_bytes()  # ScenicGuide.scenicLocation(2)
    return _scenic(0, field)  # SCENIC_LOCATION msgType value 0


def send_scenic_item_info(file_name: str, subtitle_content: str) -> bytes:
    inner = (
        Writer().string(1, file_name).string(2, subtitle_content).to_bytes()
    )  # ScenicItemInfoReq.fileName(1), fileContent(2)
    field = Writer().message(3, inner).to_bytes()  # scenicItemInfoReq(3)
    return _scenic(1, field)  # SCENIC_ITEM_INFO_REQ msgType value 1


def send_scenic_play_progress(line: int) -> bytes:
    inner = Writer()
    if line:
        inner.varint(1, line)  # ScenicGuidePlayProgressSync.line(1)
    field = Writer().message(5, inner.to_bytes()).to_bytes()  # scenicGuidePlayProgressSync(5)
    return _scenic(3, field)  # SCENIC_GUIDE_PLAY_PROGRESS_SYNC msgType value 3


# ── RingSettings + BleCentral (ring / accessory) ────────────────────────────

def show_ring_operation_guide() -> bytes:
    # RING_OPERATION_GUIDE=0 is the default msgType and is omitted (proto3).
    return _envelope(E.MessageType.RING_SETTINGS, E.EnvelopeField.RING_SETTINGS, b"")


def ring_ota_req_update(firmware_version: str, firmware_size: int) -> bytes:
    inner = Writer().string(E.RingFwotaStartReqField.FIRMWARE_VERSION, firmware_version)
    inner.varint(E.RingFwotaStartReqField.FIRMWARE_SIZE, firmware_size)
    sub = Writer().varint(E.RingSettingsField.MSG_TYPE, int(E.RingSettingsMessageType.RING_FWOTA_START_REQ))
    sub.message(E.RingSettingsField.FWOTA_START_REQ, inner.to_bytes())
    return _envelope(E.MessageType.RING_SETTINGS, E.EnvelopeField.RING_SETTINGS, sub.to_bytes())


def ring_ota_package(block_idx: int, block_data: bytes) -> bytes:
    inner = Writer()
    if block_idx:
        inner.varint(E.RingFwotaUpdateDataField.BLOCK_IDX, block_idx)
    inner.bytes(E.RingFwotaUpdateDataField.BLOCK_DATA, block_data)
    sub = Writer().varint(E.RingSettingsField.MSG_TYPE, int(E.RingSettingsMessageType.RING_FWOTA_UPDATE_DATA))
    sub.message(E.RingSettingsField.FWOTA_UPDATE_DATA, inner.to_bytes())
    return _envelope(E.MessageType.RING_SETTINGS, E.EnvelopeField.RING_SETTINGS, sub.to_bytes())


# The GLASSES act as the BLE central for both accessories. The scan is
# device-agnostic (it returns every peripheral in range), so the app tells the
# ring from the speaker purely by the advertised ScanInfo.name prefix.
RING_ADVERTISED_NAME_PREFIX = "INMORing"
SPEAKER_ADVERTISED_NAME_PREFIX = "INMO SP"


def _mac_bytes(mac: str | bytes) -> bytes:
    """The connect/unbind/battery mac field.

    On the wire it is a length-delimited ``bytes`` field, but the glasses read it
    with toStringUtf8, so a MAC string is just its UTF-8 form and the raw
    ScanInfo.mac bytes from a scan reply pass straight through. Echoing the exact
    bytes the scan reported is the byte-faithful path, so accept either.
    """
    return mac.encode("utf-8") if isinstance(mac, str) else bytes(mac)


def _ble_central(msg_type: E.BleCentralMessageType, field: int, submessage: bytes) -> bytes:
    sub = Writer().varint(E.BleCentralField.MSG_TYPE, int(msg_type))
    sub.message(field, submessage)
    return _envelope(E.MessageType.BLE_CENTRAL, E.EnvelopeField.BLE_CENTRAL, sub.to_bytes())


def ble_central_scan(enable: bool = True) -> bytes:
    """Put the glasses into (or out of) accessory-scan mode (BleCentral SCAN_REQ).

    The BleScanReq submessage is present either way (the oneof selects it); a
    stop carries an empty BleScanReq because isScan=false is a proto3 default and
    is omitted, matching the app's GeneratedMessageLite output.
    """
    inner = Writer()
    if enable:
        inner.bool(E.BleCentralScanReqField.IS_SCAN, True)
    return _ble_central(E.BleCentralMessageType.SCAN_REQ, E.BleCentralField.SCAN_REQ, inner.to_bytes())


def ble_central_connect(mac: str | bytes) -> bytes:
    """Pair/bind an accessory to the glasses by MAC (BleCentral CONNECT_REQ).

    This is the single pair-and-bond step for both ring and speaker: the glasses
    reply with a BleConnectRsp carrying isConnected + isBonded. Pass the MAC as
    the exact bytes reported by the scan (or as an uppercase colon string).
    """
    inner = Writer().bytes(E.BleCentralConnectReqField.MAC, _mac_bytes(mac)).to_bytes()
    return _ble_central(E.BleCentralMessageType.CONNECT_REQ, E.BleCentralField.CONNECT_REQ, inner)


def ble_central_unbind(mac: str | bytes) -> bytes:
    inner = Writer().bytes(E.BleCentralUnbindReqField.MAC, _mac_bytes(mac)).to_bytes()
    return _ble_central(E.BleCentralMessageType.UNBIND_REQ, E.BleCentralField.UNBIND_REQ, inner)


def ble_central_battery_req(mac: str | bytes) -> bytes:
    inner = Writer().bytes(E.BleCentralBatteryReqField.MAC, _mac_bytes(mac)).to_bytes()  # RingBatteryReq.mac(1)
    return _ble_central(E.BleCentralMessageType.RING_BATTERY_REQ, E.BleCentralField.BATTERY_REQ, inner)


def ble_central_ring_config(
    *, go_key_short_press: bool = False, go_key_double_click: bool = False, go_key_long_press: bool = False
) -> bytes:
    """Configure ring GO-key gesture pass-through (BleCentral RING_CONFIG).

    Each true flag lets that gesture through to the glasses; a false flag is a
    proto3 default and is omitted, matching the app.
    """
    inner = Writer()
    if go_key_short_press:
        inner.bool(E.RingConfigField.GO_KEY_SHORT_PRESS, True)
    if go_key_double_click:
        inner.bool(E.RingConfigField.GO_KEY_DOUBLE_CLICK, True)
    if go_key_long_press:
        inner.bool(E.RingConfigField.GO_KEY_LONG_PRESS, True)
    return _ble_central(E.BleCentralMessageType.RING_CONFIG, E.BleCentralField.RING_CONFIG, inner.to_bytes())


def classify_accessory(name: str) -> str | None:
    """Map a scanned ScanInfo.name to "ring" / "speaker" / None."""
    if name.startswith(RING_ADVERTISED_NAME_PREFIX):
        return "ring"
    if name.startswith(SPEAKER_ADVERTISED_NAME_PREFIX):
        return "speaker"
    return None


def _field(fields: list[tuple[int, int, object]], field_no: int) -> object:
    for f, _wire, value in fields:
        if f == field_no:
            return value
    return None


def _as_int32(value: object) -> int:
    # rssi / battery are int32: parse_fields hands back an unsigned varint, so
    # fold the top bit back to a signed value.
    n = int(value) if isinstance(value, int) else 0
    return n - (1 << 32) if n >= (1 << 31) else n


def parse_ble_central(payload: bytes) -> dict | None:
    """Decode a received BleCentral envelope reply into a plain dict.

    Returns None when the envelope carries no bleCentral submessage (field 32).
    The dict always has ``msg_type`` (a BleCentralType value) plus, by reply
    kind: ``devices`` (scan), ``connect`` / ``unbind`` (mac + bond flags),
    ``battery`` (mac + level), or ``key`` (a ring gesture event).
    """
    sub = _field(parse_fields(payload), int(E.EnvelopeField.BLE_CENTRAL))
    if not isinstance(sub, (bytes, bytearray)):
        return None
    inner = parse_fields(bytes(sub))
    result: dict = {"msg_type": int(_field(inner, int(E.BleCentralField.MSG_TYPE)) or 0)}

    scan = _field(inner, int(E.BleCentralField.SCAN_RSP))
    if isinstance(scan, (bytes, bytearray)):
        devices = []
        for f, _wire, value in parse_fields(bytes(scan)):
            if f == int(E.BleScanRspField.DEVICE_LIST) and isinstance(value, (bytes, bytearray)):
                info = parse_fields(bytes(value))
                name = _field(info, int(E.ScanInfoField.NAME)) or b""
                mac = _field(info, int(E.ScanInfoField.MAC)) or b""
                name_str = bytes(name).decode("utf-8", "replace")
                devices.append(
                    {
                        "name": name_str,
                        "mac": bytes(mac),
                        "mac_str": bytes(mac).decode("utf-8", "replace"),
                        "rssi": _as_int32(_field(info, int(E.ScanInfoField.RSSI)) or 0),
                        "kind": classify_accessory(name_str),
                    }
                )
        result["devices"] = devices

    for key, field_no, mac_field, flags in (
        ("connect", E.BleCentralField.CONNECT_RSP, E.BleConnectRspField.MAC,
         (("is_connected", E.BleConnectRspField.IS_CONNECTED), ("is_bonded", E.BleConnectRspField.IS_BONDED))),
        ("unbind", E.BleCentralField.UNBIND_RSP, E.BleUnbindRspField.MAC,
         (("is_bonded", E.BleUnbindRspField.IS_BONDED),)),
    ):
        body = _field(inner, int(field_no))
        if isinstance(body, (bytes, bytearray)):
            b = parse_fields(bytes(body))
            mac = bytes(_field(b, int(mac_field)) or b"")
            entry = {"mac": mac, "mac_str": mac.decode("utf-8", "replace")}
            for label, ff in flags:
                entry[label] = bool(_field(b, int(ff)) or 0)
            result[key] = entry

    battery = _field(inner, int(E.BleCentralField.BATTERY_REPORT))
    if isinstance(battery, (bytes, bytearray)):
        b = parse_fields(bytes(battery))
        mac = bytes(_field(b, int(E.RingBatteryReportField.MAC)) or b"")
        result["battery"] = {
            "mac": mac,
            "mac_str": mac.decode("utf-8", "replace"),
            "battery_level": _as_int32(_field(b, int(E.RingBatteryReportField.BATTERY_LEVEL)) or 0),
        }

    key_report = _field(inner, int(E.BleCentralField.KEY_REPORT))
    if isinstance(key_report, (bytes, bytearray)):
        b = parse_fields(bytes(key_report))
        result["key"] = {
            "key_code": int(_field(b, int(E.RingKeyReportField.KEY_CODE)) or 0),
            "is_press": bool(_field(b, int(E.RingKeyReportField.IS_PRESS)) or 0),
            "click_count": int(_field(b, int(E.RingKeyReportField.CLICK_COUNT)) or 0),
            "long_press_time": int(_field(b, int(E.RingKeyReportField.LONG_PRESS_TIME)) or 0),
        }
    return result


def go_key_gesture(parsed: dict | None) -> E.RingKeyCode | None:
    """Return the GO-key gesture in a parsed BleCentral reply, or None.

    GO_CLICK (single) and GO_LONG_PRESS (long) are the two glasses GO-key
    gestures a controller acts on; touch-ring gestures and non-key replies
    return None so callers can ignore them.
    """
    if not parsed or "key" not in parsed:
        return None
    key_code = parsed["key"]["key_code"]
    if key_code == E.RingKeyCode.GO_CLICK:
        return E.RingKeyCode.GO_CLICK
    if key_code == E.RingKeyCode.GO_LONG_PRESS:
        return E.RingKeyCode.GO_LONG_PRESS
    return None


# ── SwitchApplication (STARTING_APPLICATION, distinct from AiChat switch) ────

def switch_application(app_type: E.SwitchApplicationType, oc_type: E.OpenOrCloseType) -> bytes:
    sub = Writer()
    if int(app_type):
        sub.varint(E.SwitchApplicationField.MSG_TYPE, int(app_type))
    if int(oc_type):
        sub.varint(E.SwitchApplicationField.OPEN_OR_CLOSE_TYPE, int(oc_type))
    return _envelope(E.MessageType.STARTING_APPLICATION, E.EnvelopeField.SWITCHAPP, sub.to_bytes())


# ── Navigation ──────────────────────────────────────────────────────────────

def _navigation(msg_type: E.NavigationMessageType, field_no: int, submessage: bytes) -> bytes:
    sub = Writer()
    if int(msg_type):
        sub.varint(E.NavigationField.MSG_TYPE, int(msg_type))
    sub.message(field_no, submessage)
    return _envelope(E.MessageType.NAVIGATION, E.EnvelopeField.NAVIGATION, sub.to_bytes())


def navigation_destination_arrived(total_time: int, total_distance: int) -> bytes:
    inner = Writer()
    if total_distance:
        inner.varint(E.NavigationDestinationArrivedField.NAVIGATION_TOTAL_DISTANCE, total_distance)
    if total_time:
        inner.varint(E.NavigationDestinationArrivedField.NAVIGATION_TOTAL_TIME, total_time)
    return _navigation(
        E.NavigationMessageType.NAVIGATION_DESTINATION_ARRIVED,
        E.NavigationField.NAVIGATION_DESTINATION_ARRIVED,
        inner.to_bytes(),
    )


def navigation_guide_info(
    guide_type: E.NavigationGuideType, road_name: str, distance: int, country_code: str | None = None
) -> bytes:
    inner = Writer()
    if int(guide_type):
        inner.varint(E.NavigationGuideInfoField.GUIDE_TYPE, int(guide_type))
    inner.string(E.NavigationGuideInfoField.ROAD_NAME, road_name)
    if distance:
        inner.varint(E.NavigationGuideInfoField.DISTANCE, distance)
    if country_code:
        inner.string(E.NavigationGuideInfoField.COUNTRY_CODE, country_code)
    return _navigation(
        E.NavigationMessageType.NAVIGATION_GUIDE_INFO,
        E.NavigationField.NAVIGATION_GUIDE_INFO,
        inner.to_bytes(),
    )


def navigation_lat_lon(lon: float, lat: float) -> bytes:
    # NavigationLatLon carries only lon(1) and lat(2) (both double). Per the GO3
    # producer setNavigationLocation, altitude/speed/bearing are not part of this
    # message; they belong to NavigationSimulateLocation.
    inner = Writer().double(E.NavigationLatLonField.LON, lon).double(E.NavigationLatLonField.LAT, lat).to_bytes()
    return _navigation(
        E.NavigationMessageType.NAVIGATION_LAT_LON,
        E.NavigationField.NAVIGATION_LAT_LON,
        inner,
    )


def navigation_starting_direction(angle: float) -> bytes:
    inner = Writer().float(E.NavigationStartingDirectionField.SENSOR_ANGLE, angle).to_bytes()
    return _navigation(
        E.NavigationMessageType.NAVIGATION_STARTING_DIRECTION,
        E.NavigationField.NAVIGATION_STARTING_DIRECTION,
        inner,
    )


def navigation_speed(speed: float) -> bytes:
    inner = Writer().float(E.NavigationSpeedField.SPEED, speed).to_bytes()
    return _navigation(
        E.NavigationMessageType.NAVIGATION_SENSOR_INFO,
        E.NavigationField.NAVIGATION_SENSOR_INFO,
        inner,
    )


def navigation_remaining_distance(distance: int, remaining_time: int, reach_time: str | None = None) -> bytes:
    inner = Writer()
    if distance:
        inner.varint(E.NavigationRemainingDistanceField.REMAINING_DISTANCE, distance)
    if remaining_time:
        inner.varint(E.NavigationRemainingDistanceField.REMAINING_TIME, remaining_time)
    if reach_time:
        inner.string(E.NavigationRemainingDistanceField.REACH_TIME, reach_time)
    return _navigation(
        E.NavigationMessageType.NAVIGATION_REMAINING_DISTANCE_INFO,
        E.NavigationField.NAVIGATION_REMAINING_DISTANCE_INFO,
        inner.to_bytes(),
    )


# ── Supported modules + OTA tip ─────────────────────────────────────────────

def send_supported_modules() -> bytes:
    # SupportedModules field 1 supportedModulesType is repeated; value 2 is NAVIGATION_MODULES.
    sub = Writer().varint(1, 2).to_bytes()
    return _envelope(E.MessageType.SUPPORTED_MODULES, E.EnvelopeField.SUPPORTED_MODULES, sub)


def send_show_ota_tip() -> bytes:
    inner = Writer().message(E.OtaField.SHOW_OTA_TIP, b"").to_bytes()  # OtaShowOtaTip empty
    sub = Writer().varint(E.OtaField.MSG_TYPE, int(E.OtaMessageType.SHOW_OTA_TIP)).raw(inner).to_bytes()
    return _envelope(E.MessageType.OTA, E.EnvelopeField.OTAMESSAGE, sub)


# The glasses-app feature builders live in messages_apps to keep this file under
# the size ceiling; they share _envelope and are re-exported here so callers and
# the manifest keep resolving them as messages.<builder>. The import sits at the
# end because messages_apps imports _envelope back from this module.
from .messages_apps import (  # noqa: F401
    ar_identify_image,
    ar_identify_response,
    message_reminder_notification,
    photo_translate_ack,
    photo_translate_content,
    photo_translate_info,
    prepare_start_module_response,
    speed_note_asr,
    speed_note_audio,
    speed_note_command,
    speed_note_current_time,
    speed_note_exception,
    speed_note_photo_ack,
    speed_note_photo_count,
    super_record_asr,
    super_record_command,
    super_record_current_time,
    super_record_exception,
    super_record_setting,
    voice_subtitle_asr,
    voice_subtitle_command,
    voice_subtitle_exception,
)
