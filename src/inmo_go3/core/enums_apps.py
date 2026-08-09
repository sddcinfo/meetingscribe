"""Field numbers and enum values for the glasses-app feature messages.

Split out of core.enums to stay under the file-size ceiling and re-exported from
there, so callers keep using ``enums.<Name>``. Same rule as core.enums: every
value is read straight from the sibling *Proto.java classes and must not be
"tidied"; the glasses match on the exact number.
"""

from __future__ import annotations

from enum import IntEnum


# PhotoTranslateProto. Carried by MessageType.PHOTO_TRANSLATE(32) in envelope
# field EnvelopeField.PHOTO_TRANSLATE(35). PhotoTranslateInfo is the inbound
# capture from the glasses (target language + JPEG); Content/Ack are the phone's
# replies. PHOTO_QUESTION=0 is the msgType default and is omitted on the wire.
class PhotoTranslateMessageType(IntEnum):
    PHOTO_QUESTION = 0
    PHOTO_TRANSLATE_CONTENT = 1
    PHOTO_TRANSLATE_PHOTO_ACK = 2


class PhotoTranslateField(IntEnum):
    MSG_TYPE = 1
    PHOTO_TRANSLATE_INFO = 2
    PHOTO_TRANSLATE_CONTENT = 3
    PHOTO_TRANSLATE_ACK = 4


class PhotoTranslateInfoField(IntEnum):
    # Both are ByteString on the wire; targetLanguage carries a UTF-8 tag.
    TARGET_LANGUAGE = 1
    PHOTO_TRANSLATE_DATA = 2


class PhotoTranslateContentField(IntEnum):
    CONTENT = 1
    ISFINISH = 2


class PhotoTranslateAckField(IntEnum):
    PHOTO_IS_RECEIVED = 1


# VoiceSubtitleProto. MessageType.VOICE_SUBTITLE(18) in envelope field
# EnvelopeField.VOICE_SUBTITLE(21). Live source-language captions, no translation.
class VoiceSubtitleMessageType(IntEnum):
    VOICE_SUBTITLE_COMMAND = 0
    VOICE_SUBTITLE_ASR = 1
    VOICE_SUBTITLE_EXCEPTION = 2


class VoiceSubtitleCommand(IntEnum):
    START_VOICE_SUBTITLE = 0
    STOP_VOICE_SUBTITLE = 1


class VoiceSubtitleField(IntEnum):
    MSG_TYPE = 1
    VOICE_SUBTITLE_COMMAND = 2
    VOICE_SUBTITLE_ASR_CONTENT = 3
    VOICE_SUBTITLE_EXCEPTION = 4


class VoiceSubtitleAsrContentField(IntEnum):
    VOICE_SUBTITLE_CONTENT = 1
    VOICE_SUBTITLE_ISFINISH = 2


class VoiceSubtitleExceptionField(IntEnum):
    EXCEPTION_CODE = 1
    EXCEPTION_CONTENT = 2


# SuperRecordProto. The long-form recorder. Its envelope msgType is
# MessageType.SOUND_RECORD(10) (NOT a "SuperRecord" MessageType, which does not
# exist), carried in envelope field EnvelopeField.SUPER_RECORD(13). COMMAND=0 is
# the SuperRecord.msgType default and is omitted.
class SuperRecordMessageType(IntEnum):
    SUPER_RECORD_COMMAND = 0
    SUPER_RECORD_ASR = 1
    SUPER_RECORD_ONLINE = 2
    SUPER_RECORD_OFFLINE = 3
    SUPER_RECORD_SETTING = 4
    SUPER_RECORD_EXCEPTION = 5
    SUPER_RECORD_CURRENT_TIME = 6


class SuperRecordCommand(IntEnum):
    START = 0
    STOP = 1
    TIMEOUT_STOP = 2
    NO_MEMORY_STOP = 3
    PAUSE = 4
    RESUME = 5
    START_OFFLINE = 6
    STOP_OFFLINE = 7


class SuperRecordField(IntEnum):
    MSG_TYPE = 1
    SUPER_RECORD_COMMAND = 2
    SUPER_RECORD_ASR_CONTENT = 3
    ONLINE_CONTENT = 4
    OFFLINE_CONTENT = 5
    SUPER_RECORD_SETTING = 6
    SUPER_RECORD_EXCEPTION = 7
    SUPER_RECORD_CURRENT_TIME = 8


class SuperRecordAsrContentField(IntEnum):
    SUPER_RECORD_CONTENT = 1
    SUPER_RECORD_ISFINISH = 2


class SuperRecordExceptionField(IntEnum):
    EXCEPTION_CODE = 1
    EXCEPTION_CONTENT = 2


class SuperRecordCurrentTimeField(IntEnum):
    CURRENT_TIME = 1


class SuperRecordSettingField(IntEnum):
    RECORD_APP_LIST = 1  # repeated SuperRecordSettingInfo


class SuperRecordSettingInfoField(IntEnum):
    RECORD_APP = 1
    IS_RECORD = 2


class SuperRecordSettingApp(IntEnum):
    PHONE = 0
    WECHAT = 1
    FLYBOOK = 2
    DINGDING = 3


# FastSpeedNoteProto (AI Note / speed note). Its envelope msgType is
# MessageType.CONVERSATION_RECORD(12) (NOT the envelope carrier field number 15,
# which the feature catalog conflates), carried in EnvelopeField.FAST_SPEED_NOTE(15).
# COMMAND=0 is the FastSpeedNote.msgType default and is omitted.
class FastSpeedNoteMessageType(IntEnum):
    COMMAND = 0
    ASR = 1
    ONLINE = 2
    OFFLINE = 3
    EXCEPTION = 4
    CURRENT_TIME = 5


class FastSpeedNoteCommand(IntEnum):
    START_SPEEDNOTE = 0
    STOP_SPEEDNOTE = 1
    TIMEOUT_STOP_SPEEDNOTE = 2
    NO_MEMORY_STOP_SPEEDNOTE = 3
    START_SPEEDNOTE_OFFLINE = 4
    STOP_SPEEDNOTE_OFFLINE = 5


class FastSpeedNoteField(IntEnum):
    MSG_TYPE = 1
    SPEED_NOTE_COMMAND = 2
    SPEED_NOTE_ASR_CONTENT = 3
    ONLINE_CONTENT = 4
    OFFLINE_CONTENT = 5
    FAST_SPEED_NOTE_EXCEPTION = 6
    SPEEDNOTE_CURRENT_TIME = 7


class FastSpeedNoteAsrContentField(IntEnum):
    SPEEDNOTE_CONTENT = 1
    SPEEDNOTE_ISFINISH = 2


class FastSpeedNoteContentType(IntEnum):
    SPEEDNOTE_IMAGE = 0
    SPEEDNOTE_AUDIO = 1


class FastSpeedNoteContentField(IntEnum):
    TYPE = 1
    PHOTO = 2
    SPEEDNOTE_PHOTO_NAME = 3
    SPEEDNOTE_AUDIO_TIME = 4
    PHOTO_IS_RECEIVED = 5
    SPEEDNOTE_PHONE_PHOTO_COUNT = 6


class FastSpeedNoteExceptionField(IntEnum):
    EXCEPTION_CODE = 1
    EXCEPTION_CONTENT = 2


class FastSpeedNoteCurrentTimeField(IntEnum):
    CURRENT_TIME = 1


# ArIdentifyResponseProto (AR face recognition). MessageType.AR_FACE_RECOGNITION(13)
# in envelope field EnvelopeField.ARIDENTIFY(16). The capture image arrives as an
# ImageData of ImageType.IAMGE_AR_IDENTIFY(0).
class ArIdentifyStatus(IntEnum):
    AR_SUCCESS = 0
    AR_FAIL = 1
    EMPTY_CONTACTS = 2
    NO_MATCH_FOUND = 3


class ArIdentifyErrorMsg(IntEnum):
    IDENTIFY_ERROR_FAIL = 0
    IDENTIFY_ERROR_FACEENGINE_INITFAIL = 1
    IDENTIFY_ERROR_BITMAP_ERROR = 2
    IDENTIFY_ERROR_TRANSFOR_MERROR = 3
    IDENTIFY_ERROR_FACEINFO_ERROR = 4
    IDENTIFY_ERROR_ISPROCESSING = 5
    IDENTIFY_ERROR_FACEFEATURE_ERROR = 6
    IDENTIFY_ERROR_FACEREGISTERINFO_ERROR = 7
    IDENTIFY_ERROR_SIMILAR_ERROR = 8


class ArIdentifyResponseField(IntEnum):
    NAME = 1
    JOB_POSITION = 2
    COMPANY = 3
    STATUS = 4
    AR_IDENTIFY_ERROR_MSG = 5
    AR_INIT_ERROR_CODE = 6
    FACE_SIMILAR = 7


# PrepareStartApplicationProto (module-start handshake). MessageType.
# PREPARE_START_APPLICATION(28) in envelope field EnvelopeField.PREPARE_START_MODULE(31).
class PrepareStartModuleType(IntEnum):
    PREPARE_START_AR_FACE_RECOGNITION = 0


class PrepareStartApplicationField(IntEnum):
    MODULE_TYPE = 1
    MODULE_RESPONSE = 2


class PrepareStartModuleResponseField(IntEnum):
    IS_PREPARE_COMPLETE = 1


# MessageReminderProto (notifications and incoming-call info). MessageType.
# MESSAGE_REMINDER(4) in envelope field EnvelopeField.MESSAGE_REMINDER(7).
# APP_NOTIFICATION_INFO=0 is the msgType default and is omitted.
class MessageReminderMessageType(IntEnum):
    APP_NOTIFICATION_INFO = 0
    USER_CALL_INFO = 1
    USER_CALL_SEARCH_NAME = 2
    GLASS_TTS_INFO = 3
    MESSAGE_BROADCAST_IGNORE = 4


class MessageReminderField(IntEnum):
    MSG_TYPE = 1
    APP_NOTIFICATION_INFO = 2
    MOBILE_PHONE_NOTIF = 3
    SEARCHNAME_PHONE_NOTIF = 4
    GLASS_TTS_INFO = 5
    MESSAGE_BROADCAST_IGNORE = 6


class AppNotificationInfoField(IntEnum):
    # packageName/title/content are ByteString (UTF-8); type is int32; time int64.
    PACKAGE_NAME = 1
    TYPE = 2
    TITLE = 3
    CONTENT = 4
    TIME = 5


class CallType(IntEnum):
    # MobilePhoneNotif.type; kept for reference (the incoming-call push is not built).
    OUTGOING = 0
    INCOMING = 1
    REJECT = 2
    IDLE = 3
    STATE_ACTIVE_CALL = 4
    STATE_TWC_CALL_WAITING = 5
    STATE_TWC_CALL_ON_HELD = 6
    STATE_ON_HELD_NO_ACTIVE = 7


class AiCallCtrl(IntEnum):
    # AiChat.aiCallCtrl(12) -> AiCommandCallCtrl.aiCallCtrl(1). Only ANSWER=1 is
    # confirmed in the decompile (InmoAiSkillManager.handleAnswerCall sends 1);
    # other actions (hang up, reject) were not observed, so drive them by raw int.
    ANSWER = 1
