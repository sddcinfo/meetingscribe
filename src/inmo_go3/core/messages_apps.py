"""Builders for the glasses-app feature messages (ported from the decompile).

These are the remaining ProtocolGenerateHelper producers for the on-glasses
apps: photo translate, voice subtitle, super record, speed note (AI Note), AR
face identify, and notification / message reminder. They share the envelope
helper with core.messages and are re-exported from there, so callers keep using
``messages.<builder>``. Same rules as core.messages: fields are emitted in
ascending field-number order with proto3 omit-default semantics, so the bytes
match the app's protobuf-lite output.

None of these is hardware-validated; they are faithful ports. Where the app has
no producer of its own (the inbound capture carriers, PhotoTranslateInfo and the
AR ImageData), the message form is taken straight from the *Proto.java schema so
we can drive or replay it; that is called out per builder.
"""

from __future__ import annotations

from . import enums as E
from .messages import _envelope
from .protobuf import Writer

# ── PhotoTranslate (MessageType 32, envelope field 35) ──────────────────────

def photo_translate_info(target_language: str, image: bytes) -> bytes:
    """Build a PhotoTranslateInfo (PHOTO_QUESTION): target language + JPEG bytes.

    In the app this message travels glasses->phone (the wearer's capture); the
    app has no producer for it. We build it from the proto schema so the capture
    can be injected or replayed. PHOTO_QUESTION=0 is the msgType default (omitted).
    """
    inner = Writer()
    if target_language:
        inner.bytes(E.PhotoTranslateInfoField.TARGET_LANGUAGE, target_language.encode("utf-8"))
    if image:
        inner.bytes(E.PhotoTranslateInfoField.PHOTO_TRANSLATE_DATA, image)
    sub = Writer().message(E.PhotoTranslateField.PHOTO_TRANSLATE_INFO, inner.to_bytes()).to_bytes()
    return _envelope(E.MessageType.PHOTO_TRANSLATE, E.EnvelopeField.PHOTO_TRANSLATE, sub)


def photo_translate_content(content: str, is_finished: bool = True) -> bytes:
    """Push the OCR+translation result to the lens (ProtocolGenerateHelper.photoTranslateContent)."""
    inner = Writer()
    if content:
        inner.bytes(E.PhotoTranslateContentField.CONTENT, content.encode("utf-8"))
    if is_finished:
        inner.bool(E.PhotoTranslateContentField.ISFINISH, True)
    sub = (
        Writer()
        .varint(E.PhotoTranslateField.MSG_TYPE, int(E.PhotoTranslateMessageType.PHOTO_TRANSLATE_CONTENT))
        .message(E.PhotoTranslateField.PHOTO_TRANSLATE_CONTENT, inner.to_bytes())
        .to_bytes()
    )
    return _envelope(E.MessageType.PHOTO_TRANSLATE, E.EnvelopeField.PHOTO_TRANSLATE, sub)


def photo_translate_ack() -> bytes:
    """Ack the received capture (ProtocolGenerateHelper.photoTranslateAckMessage)."""
    inner = Writer().bool(E.PhotoTranslateAckField.PHOTO_IS_RECEIVED, True).to_bytes()
    sub = (
        Writer()
        .varint(E.PhotoTranslateField.MSG_TYPE, int(E.PhotoTranslateMessageType.PHOTO_TRANSLATE_PHOTO_ACK))
        .message(E.PhotoTranslateField.PHOTO_TRANSLATE_ACK, inner)
        .to_bytes()
    )
    return _envelope(E.MessageType.PHOTO_TRANSLATE, E.EnvelopeField.PHOTO_TRANSLATE, sub)


# ── VoiceSubtitle (MessageType 18, envelope field 21) ───────────────────────

def voice_subtitle_command(command: E.VoiceSubtitleCommand) -> bytes:
    """Start/stop the voice-subtitle app.

    The app opens the app via the AiChat switch and has no direct command
    producer; the message form is taken from VoiceSubtitleProto. COMMAND=0 is the
    msgType default (omitted) and START_VOICE_SUBTITLE=0 is the command default.
    """
    inner = Writer()
    if int(command):
        inner.varint(E.VoiceSubtitleField.VOICE_SUBTITLE_COMMAND, int(command))
    return _envelope(E.MessageType.VOICE_SUBTITLE, E.EnvelopeField.VOICE_SUBTITLE, inner.to_bytes())


def voice_subtitle_asr(text: str, is_finished: bool = False) -> bytes:
    """Push a caption line to the lens (ProtocolGenerateHelper.voiceSubtitleASRMessage)."""
    content = Writer()
    if text:
        content.bytes(E.VoiceSubtitleAsrContentField.VOICE_SUBTITLE_CONTENT, text.encode("utf-8"))
    if is_finished:
        content.bool(E.VoiceSubtitleAsrContentField.VOICE_SUBTITLE_ISFINISH, True)
    sub = (
        Writer()
        .varint(E.VoiceSubtitleField.MSG_TYPE, int(E.VoiceSubtitleMessageType.VOICE_SUBTITLE_ASR))
        .message(E.VoiceSubtitleField.VOICE_SUBTITLE_ASR_CONTENT, content.to_bytes())
        .to_bytes()
    )
    return _envelope(E.MessageType.VOICE_SUBTITLE, E.EnvelopeField.VOICE_SUBTITLE, sub)


def voice_subtitle_exception(code: int, content: str) -> bytes:
    """ProtocolGenerateHelper.voiceSubtitleExceptionMessage."""
    exc = Writer()
    if code:
        exc.varint(E.VoiceSubtitleExceptionField.EXCEPTION_CODE, code)
    if content:
        exc.bytes(E.VoiceSubtitleExceptionField.EXCEPTION_CONTENT, content.encode("utf-8"))
    sub = (
        Writer()
        .varint(E.VoiceSubtitleField.MSG_TYPE, int(E.VoiceSubtitleMessageType.VOICE_SUBTITLE_EXCEPTION))
        .message(E.VoiceSubtitleField.VOICE_SUBTITLE_EXCEPTION, exc.to_bytes())
        .to_bytes()
    )
    return _envelope(E.MessageType.VOICE_SUBTITLE, E.EnvelopeField.VOICE_SUBTITLE, sub)


# ── SuperRecord (MessageType SOUND_RECORD=10, envelope field 13) ────────────

def _super_record(msg_type: E.SuperRecordMessageType, *fields: bytes) -> bytes:
    sub = Writer()
    if int(msg_type):
        sub.varint(E.SuperRecordField.MSG_TYPE, int(msg_type))
    for f in fields:
        sub.raw(f)
    return _envelope(E.MessageType.SOUND_RECORD, E.EnvelopeField.SUPER_RECORD, sub.to_bytes())


def super_record_command(command: E.SuperRecordCommand) -> bytes:
    """Start/stop/pause/resume the recorder (covers pauseOrResume + stopTimeOut).

    msgType SUPER_RECORD_COMMAND=0 is the default and is omitted; START=0 is the
    command default, so a start carries an empty SuperRecord submessage.
    """
    field = Writer()
    if int(command):
        field.varint(E.SuperRecordField.SUPER_RECORD_COMMAND, int(command))
    return _super_record(E.SuperRecordMessageType.SUPER_RECORD_COMMAND, field.to_bytes())


def super_record_asr(text: str, is_finished: bool = False) -> bytes:
    """ProtocolGenerateHelper.superRecordASRMessage: a live transcript line."""
    content = Writer()
    if text:
        content.bytes(E.SuperRecordAsrContentField.SUPER_RECORD_CONTENT, text.encode("utf-8"))
    if is_finished:
        content.bool(E.SuperRecordAsrContentField.SUPER_RECORD_ISFINISH, True)
    field = Writer().message(E.SuperRecordField.SUPER_RECORD_ASR_CONTENT, content.to_bytes()).to_bytes()
    return _super_record(E.SuperRecordMessageType.SUPER_RECORD_ASR, field)


def super_record_current_time(timestamp: int) -> bytes:
    """ProtocolGenerateHelper.superRecordCurrentTime."""
    inner = Writer().varint(E.SuperRecordCurrentTimeField.CURRENT_TIME, timestamp).to_bytes()
    field = Writer().message(E.SuperRecordField.SUPER_RECORD_CURRENT_TIME, inner).to_bytes()
    return _super_record(E.SuperRecordMessageType.SUPER_RECORD_CURRENT_TIME, field)


def super_record_exception(code: int, content: str) -> bytes:
    """ProtocolGenerateHelper.superRecordExceptionMessage."""
    exc = Writer()
    if code:
        exc.varint(E.SuperRecordExceptionField.EXCEPTION_CODE, code)
    if content:
        exc.bytes(E.SuperRecordExceptionField.EXCEPTION_CONTENT, content.encode("utf-8"))
    field = Writer().message(E.SuperRecordField.SUPER_RECORD_EXCEPTION, exc.to_bytes()).to_bytes()
    return _super_record(E.SuperRecordMessageType.SUPER_RECORD_EXCEPTION, field)


def super_record_setting(record_apps: dict[E.SuperRecordSettingApp, bool]) -> bytes:
    """ProtocolGenerateHelper.superRecordSettingMessage: the per-app auto-record list.

    The app sends a single PHONE entry read from storage; we take the full list so
    any of PHONE/WECHAT/FLYBOOK/DINGDING can be set. Each entry omits its app id
    when PHONE (enum 0) and omits isRecord when false, matching proto3 defaults.
    """
    setting = Writer()
    for app, is_record in record_apps.items():
        info = Writer()
        if int(app):
            info.varint(E.SuperRecordSettingInfoField.RECORD_APP, int(app))
        if is_record:
            info.bool(E.SuperRecordSettingInfoField.IS_RECORD, True)
        setting.message(E.SuperRecordSettingField.RECORD_APP_LIST, info.to_bytes())
    field = Writer().message(E.SuperRecordField.SUPER_RECORD_SETTING, setting.to_bytes()).to_bytes()
    return _super_record(E.SuperRecordMessageType.SUPER_RECORD_SETTING, field)


# ── FastSpeedNote / AI Note (MessageType CONVERSATION_RECORD=12, envelope 15) ─

def _speed_note(msg_type: E.FastSpeedNoteMessageType, *fields: bytes) -> bytes:
    sub = Writer()
    if int(msg_type):
        sub.varint(E.FastSpeedNoteField.MSG_TYPE, int(msg_type))
    for f in fields:
        sub.raw(f)
    return _envelope(E.MessageType.CONVERSATION_RECORD, E.EnvelopeField.FAST_SPEED_NOTE, sub.to_bytes())


def speed_note_command(command: E.FastSpeedNoteCommand) -> bytes:
    """Create/stop a speed note (covers startSpeedNoteMessage / stopSpeedNoteMessage).

    msgType COMMAND=0 is omitted; START_SPEEDNOTE=0 is the command default, so a
    create carries an empty FastSpeedNote submessage.
    """
    field = Writer()
    if int(command):
        field.varint(E.FastSpeedNoteField.SPEED_NOTE_COMMAND, int(command))
    return _speed_note(E.FastSpeedNoteMessageType.COMMAND, field.to_bytes())


def speed_note_asr(text: str, is_finished: bool = False) -> bytes:
    """ProtocolGenerateHelper.speedNoteASRMessage: the transcribed note content."""
    content = Writer()
    if text:
        content.bytes(E.FastSpeedNoteAsrContentField.SPEEDNOTE_CONTENT, text.encode("utf-8"))
    if is_finished:
        content.bool(E.FastSpeedNoteAsrContentField.SPEEDNOTE_ISFINISH, True)
    field = Writer().message(E.FastSpeedNoteField.SPEED_NOTE_ASR_CONTENT, content.to_bytes()).to_bytes()
    return _speed_note(E.FastSpeedNoteMessageType.ASR, field)


def speed_note_current_time(timestamp: int) -> bytes:
    """ProtocolGenerateHelper.speedNoteCurrentTime."""
    inner = Writer().varint(E.FastSpeedNoteCurrentTimeField.CURRENT_TIME, timestamp).to_bytes()
    field = Writer().message(E.FastSpeedNoteField.SPEEDNOTE_CURRENT_TIME, inner).to_bytes()
    return _speed_note(E.FastSpeedNoteMessageType.CURRENT_TIME, field)


def speed_note_exception(code: int, content: str) -> bytes:
    """ProtocolGenerateHelper.speedNoteExceptionMessage."""
    exc = Writer()
    if code:
        exc.varint(E.FastSpeedNoteExceptionField.EXCEPTION_CODE, code)
    if content:
        exc.bytes(E.FastSpeedNoteExceptionField.EXCEPTION_CONTENT, content.encode("utf-8"))
    field = Writer().message(E.FastSpeedNoteField.FAST_SPEED_NOTE_EXCEPTION, exc.to_bytes()).to_bytes()
    return _speed_note(E.FastSpeedNoteMessageType.EXCEPTION, field)


def speed_note_audio(audio_time: int) -> bytes:
    """ProtocolGenerateHelper.speedNoteAudioMessage: an audio-burst content notice."""
    inner = (
        Writer()
        .varint(E.FastSpeedNoteContentField.TYPE, int(E.FastSpeedNoteContentType.SPEEDNOTE_AUDIO))
        .varint(E.FastSpeedNoteContentField.SPEEDNOTE_AUDIO_TIME, audio_time)
        .to_bytes()
    )
    field = Writer().message(E.FastSpeedNoteField.ONLINE_CONTENT, inner).to_bytes()
    return _speed_note(E.FastSpeedNoteMessageType.ONLINE, field)


def speed_note_photo_ack() -> bytes:
    """ProtocolGenerateHelper.speedNotePhotoAckMessage."""
    inner = Writer().bool(E.FastSpeedNoteContentField.PHOTO_IS_RECEIVED, True).to_bytes()
    field = Writer().message(E.FastSpeedNoteField.ONLINE_CONTENT, inner).to_bytes()
    return _speed_note(E.FastSpeedNoteMessageType.ONLINE, field)


def speed_note_photo_count(count: int) -> bytes:
    """ProtocolGenerateHelper.speedNotePhotoCountMessage."""
    inner = Writer().varint(E.FastSpeedNoteContentField.SPEEDNOTE_PHONE_PHOTO_COUNT, count).to_bytes()
    field = Writer().message(E.FastSpeedNoteField.ONLINE_CONTENT, inner).to_bytes()
    return _speed_note(E.FastSpeedNoteMessageType.ONLINE, field)


# ── AR face recognition (MessageType 13, envelope field 16) ─────────────────

def ar_identify_response(
    *,
    name: str | None = None,
    job_position: str | None = None,
    company: str | None = None,
    status: E.ArIdentifyStatus | None = None,
    error_msg: E.ArIdentifyErrorMsg | None = None,
    ar_init_error_code: int = -1,
    face_similar: float = -1.0,
) -> bytes:
    """Push an AR identify result to the lens (ProtocolGenerateHelper.arIdentifyResponse).

    Mirrors the app's status resolution: an error forces AR_FAIL and carries the
    error enum (plus init code / similarity when set); otherwise an explicit
    status wins, else a name implies AR_SUCCESS, else NO_MATCH_FOUND. Proto3
    defaults (AR_SUCCESS=0, IDENTIFY_ERROR_FAIL=0, 0, 0.0) are omitted.
    """
    r = Writer()
    if name:
        r.bytes(E.ArIdentifyResponseField.NAME, name.encode("utf-8"))
    if job_position:
        r.bytes(E.ArIdentifyResponseField.JOB_POSITION, job_position.encode("utf-8"))
    if company:
        r.bytes(E.ArIdentifyResponseField.COMPANY, company.encode("utf-8"))

    if error_msg is not None:
        status_value = int(E.ArIdentifyStatus.AR_FAIL)
    elif status is not None:
        status_value = int(status)
    elif name:
        status_value = int(E.ArIdentifyStatus.AR_SUCCESS)
    else:
        status_value = int(E.ArIdentifyStatus.NO_MATCH_FOUND)
    if status_value:
        r.varint(E.ArIdentifyResponseField.STATUS, status_value)

    if error_msg is not None:
        if int(error_msg):
            r.varint(E.ArIdentifyResponseField.AR_IDENTIFY_ERROR_MSG, int(error_msg))
        if ar_init_error_code != -1 and ar_init_error_code:
            r.varint(E.ArIdentifyResponseField.AR_INIT_ERROR_CODE, ar_init_error_code)
        if face_similar != -1.0 and face_similar:
            r.float(E.ArIdentifyResponseField.FACE_SIMILAR, face_similar)
    return _envelope(E.MessageType.AR_FACE_RECOGNITION, E.EnvelopeField.ARIDENTIFY, r.to_bytes())


def ar_identify_image(image: bytes, *, timestamp: int | None = None) -> bytes:
    """The AR capture carrier: an ImageData of type IAMGE_AR_IDENTIFY.

    In the app this travels glasses->phone; we build it from ImageDataProto for
    replay. imageType IAMGE_AR_IDENTIFY is enum value 0, a proto3 default, so it
    is omitted: on the wire this ImageData is distinguished by context, not by a
    type tag (unlike the screenshot ack, whose type is 2).
    """
    sub = Writer()
    if timestamp is not None and timestamp:
        sub.varint(E.ImageDataField.TIMESTAMP, timestamp)
    if image:
        sub.bytes(E.ImageDataField.IMAGE_DATA, image)
    return _envelope(E.MessageType.IMAGE, E.EnvelopeField.IMAGE, sub.to_bytes())


def prepare_start_module_response(
    module_type: E.PrepareStartModuleType = E.PrepareStartModuleType.PREPARE_START_AR_FACE_RECOGNITION,
    is_complete: bool = True,
) -> bytes:
    """Answer the glasses' module-start handshake (ProtocolGenerateHelper.prepareStartModuleResponse).

    moduleType PREPARE_START_AR_FACE_RECOGNITION=0 is the default and is omitted;
    isPrepareComplete=false is omitted, so a not-ready reply is an empty response.
    """
    resp = Writer()
    if is_complete:
        resp.bool(E.PrepareStartModuleResponseField.IS_PREPARE_COMPLETE, True)
    sub = Writer()
    if int(module_type):
        sub.varint(E.PrepareStartApplicationField.MODULE_TYPE, int(module_type))
    sub.message(E.PrepareStartApplicationField.MODULE_RESPONSE, resp.to_bytes())
    return _envelope(E.MessageType.PREPARE_START_APPLICATION, E.EnvelopeField.PREPARE_START_MODULE, sub.to_bytes())


# ── MessageReminder (notifications, MessageType 4, envelope field 7) ─────────

def message_reminder_notification(
    package_name: str,
    *,
    title: str | None = None,
    content: str | None = None,
    notif_type: int = 0,
    time: int | None = None,
) -> bytes:
    """Forward a phone-app notification to the lens (ProtocolGenerateHelper.setNotificationInfoModel).

    Carries an AppNotificationInfo. msgType APP_NOTIFICATION_INFO=0 is the default
    and is omitted. The incoming-call push (USER_CALL_INFO / MobilePhoneNotif) is
    a separate MessageReminder branch that is not built here.
    """
    info = Writer()
    if package_name:
        info.bytes(E.AppNotificationInfoField.PACKAGE_NAME, package_name.encode("utf-8"))
    if notif_type:
        info.varint(E.AppNotificationInfoField.TYPE, notif_type)
    if title:
        info.bytes(E.AppNotificationInfoField.TITLE, title.encode("utf-8"))
    if content:
        info.bytes(E.AppNotificationInfoField.CONTENT, content.encode("utf-8"))
    if time:
        info.varint(E.AppNotificationInfoField.TIME, time)
    sub = Writer().message(E.MessageReminderField.APP_NOTIFICATION_INFO, info.to_bytes()).to_bytes()
    return _envelope(E.MessageType.MESSAGE_REMINDER, E.EnvelopeField.MESSAGE_REMINDER, sub)
