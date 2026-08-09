"""Protobuf field numbers and enum values recovered from the decompiled protos.

Every value here was read straight out of the sibling *Proto.java classes
(``*_FIELD_NUMBER = N`` and enum ``NAME(N)``). The names mirror the Java enum
constants so a reader can cross-check against the decompile. Do not "tidy" a
value: the glasses match on the exact number.
"""

from __future__ import annotations

from enum import IntEnum


class EnvelopeField(IntEnum):
    """MessageProto.Message field numbers (the carrier field per submessage)."""

    VERSION = 1
    MSG_TYPE = 2
    AUDIO = 3
    IMAGE = 4
    COMMAND = 5
    MESSAGE_REMINDER = 7
    TRANSLATE = 11
    SPEECH_INSCRIPTION = 12
    SUPER_RECORD = 13
    AICHAT = 14
    FAST_SPEED_NOTE = 15
    ARIDENTIFY = 16
    IMG_MANAGER = 17
    SWITCHAPP = 18
    OTAMESSAGE = 19
    STATUS = 20
    VOICE_SUBTITLE = 21
    GLASSES_SETTINGS = 22
    DEVICE_STATUS = 23
    TOUCH = 24
    RING_SETTINGS = 25
    CONTROL_RESPONSE = 26
    BLE_CONNECT_BIND = 27
    PAY_ASSISTANT = 28
    SWITCHAPP_RESPONSE = 29
    SOUND_TRIGGER = 30
    PREPARE_START_MODULE = 31
    BLE_CENTRAL = 32
    ASSISTANT = 33
    SCENIC_GUIDE = 34
    PHOTO_TRANSLATE = 35
    NAVIGATION = 36
    BLE_HTTP_PROXY = 37
    SUPPORTED_MODULES = 38
    FILE_LOG_BIN_DATA = 39
    LOG_FILE = 40
    LOG_FLUSH_REQUEST = 41
    FILE_LOG_FETCH_COMMAND = 42
    GLASSES_PACKAGE = 43


class MessageType(IntEnum):
    """MessageTypeProto values carried in the envelope MSG_TYPE field (2)."""

    AUDIO = 0
    IMAGE = 1
    CONTROL_COMMAND = 2
    BASIS_DATA_SYNC = 3
    MESSAGE_REMINDER = 4
    CALL_CONTROL = 5
    MUSIC_CONTROL = 6
    INTERACTION_EVENTS = 7
    TRANSLATION_MASTER = 8
    SPEECH_INSCRIPTION = 9
    SOUND_RECORD = 10
    AI_ASSISTANT = 11
    CONVERSATION_RECORD = 12
    AR_FACE_RECOGNITION = 13
    IMG_MANAGER = 14
    STARTING_APPLICATION = 15
    OTA = 16
    OTHER_CONTROL_COMMANDS = 17
    VOICE_SUBTITLE = 18
    GLASSES_SETTINGS = 19
    GLASSES_STATE = 20
    RING_SETTINGS = 22
    CONTROL_RESPON = 23
    BLE_CONNECT_BIND = 24
    PAY_ASSISTANT = 25
    STARTING_APPLICATION_RESPONSE = 26
    SOUND_EVENT = 27
    PREPARE_START_APPLICATION = 28
    SCENIC_GUIDE = 29
    ASSISTANT = 30
    BLE_CENTRAL = 31
    PHOTO_TRANSLATE = 32
    NAVIGATION = 33
    BLE_HTTP_PROXY = 34
    SUPPORTED_MODULES = 35
    FILE_LOG_BIN_DATA = 36
    LOG_FILE = 37
    LOG_FLUSH_REQUEST = 38
    FILE_LOG_FETCH_COMMAND = 39
    GLASSES_PACKAGE = 40


# BleConnectBindProto
class BleConnectBindType(IntEnum):
    QUERY_BIND_STATE = 0
    BACK_LINK = 1
    BIND_USERDATA = 2
    BIND_STATUS_RESPONSE = 3
    UNBIND_RESPONSE = 4
    RECONNECT_RESPONSE = 5
    UNBIND = 6


class BleConnectBindField(IntEnum):
    MSG_TYPE = 1
    USERACCOUNT = 2
    IS_BACK_TO_LINK = 3
    BIND_STATUS = 4
    UNBIND_RESPONSE = 5
    RECONNECT_RESPONSE = 6


# TranslationMasterProto
class TranslationMessageType(IntEnum):
    TRANSLATION_SETTING = 0
    TRANSLATION_TEXT_CONTENT = 1
    TRANSLATION_PAUSE = 2
    TRANSLATION_RESUME = 3
    TRANSLATION_ERROR = 4
    TRANSLATION_SAVE = 5


class TranslationModeType(IntEnum):
    SIMULTANEOUS = 0
    DIALOGUE = 1


class GlassesCaptions(IntEnum):
    ALL_DISPLAY = 0
    ONLY_TRANSLATION = 1


class TranslationRole(IntEnum):
    PHONE = 0
    GLASSES = 1


class TranslateSelfSound(IntEnum):
    NOT = 0
    YES = 1


class TranslationMasterField(IntEnum):
    MSG_TYPE = 1
    SETTING = 2
    TEXT_CONTENT = 3
    TRANSLATION_ERROR = 4
    TRANSLATION_SAVE = 5


class TranslationSettingField(IntEnum):
    MODE_TYPE = 1
    SOURCE_LANGUAGE = 2
    TARGET_LANGUAGE = 3
    GLASSES_CAPTIONS = 4
    TRANSLATE_SELF_SOUND = 5
    IS_ONLINE_TRANSLATE = 6


class TranslationTextField(IntEnum):
    ORIGINAL_TEXT = 1
    TRANSLATION_TEXT = 2
    ROLE = 3
    IS_FINISHED = 4
    USER_SEPARATION = 5
    IS_ASR_FINISHED = 6
    IS_TRANSLATION_FINISHED = 7


# AiChatProto
class AiChatMessageType(IntEnum):
    COMMAND = 0
    CONTENT = 1
    ASR = 2
    EXCEPTION = 3
    PHOTO_COMMAND = 4
    PHOTO_QUESTION = 5
    SWITCH_APP = 6
    VOLUME_CTRL = 7
    BRIGHTNESS_CTRL = 8
    DO_NOT_DISTURB_MODE = 9
    CALL_CTRL = 10
    SHUTDOWN = 11
    TTS_STATE = 12
    TAKE_PHOTO_COMMAND = 13
    START_RECORDING_COMMAND = 14


class AiChatCommand(IntEnum):
    STOP_ANSWER = 4
    OPEN_DEEPTHINK = 5
    CLOSE_DEEPTHINK = 6
    MUTE_TTS = 2
    OPEN_TTS = 3


class AiSwitchApplicationType(IntEnum):
    TRANSLATION_MASTER_SIMULTANEOUS = 0
    TRANSLATION_MASTER_DIALOGUE = 1
    SPEECH_INSCRIPTION = 2
    SOUND_RECORD = 3
    AI_ASSISTANT = 4
    CONVERSATION_RECORD = 5
    AR_FACE_RECOGNITION = 6
    IMG_MANAGER = 7
    VOICE_SUBTITLE = 8
    GLASS_SETTING = 9
    TAKE_PHOTO = 10
    RECORD_VIDEO = 11
    SCENIC_GUIDE_GLASS = 12
    ASSISTANT_GLASS = 13
    SCANPAY = 14


class AiOpenOrCloseType(IntEnum):
    OPEN = 0
    CLOSE = 1


class AiChatField(IntEnum):
    MSG_TYPE = 1
    CHAT_COMMAND = 2
    CHAT_CONTENT = 3
    ASR_CONTENT = 4
    EXCEPTION = 5
    PHOTO_COMMAND = 6
    PHOTO_QUESTION = 7
    SWITCH_APP = 8
    VOLUME = 9
    BRIGHTNESS = 10
    DO_NOT_DISTURB_MODE = 11
    CALL_CTRL = 12
    SHUTDOWN = 13
    TTS_STATE = 14


class AiSwitchApplicationField(IntEnum):
    AI_MSG_TYPE = 1
    AI_OPEN_OR_CLOSE_TYPE = 2


# SwitchApplicationProto, carried by the STARTING_APPLICATION message type
class SwitchApplicationType(IntEnum):
    TRANSLATION_MASTER_SIMULTANEOUS = 0
    TRANSLATION_MASTER_DIALOGUE = 1
    SPEECH_INSCRIPTION = 2
    SOUND_RECORD = 3
    AI_ASSISTANT = 4
    CONVERSATION_RECORD = 5
    AR_FACE_RECOGNITION = 6
    IMG_MANAGER = 7
    VOICE_SUBTITLE = 8
    SCENIC_GUIDE = 9
    ASSISTANT = 10
    CAMERA = 11
    PHOTO_TRANSLATE = 12
    NAVIGATION = 13


class OpenOrCloseType(IntEnum):
    OPEN = 0
    CLOSE = 1


class SwitchApplicationField(IntEnum):
    MSG_TYPE = 1
    OPEN_OR_CLOSE_TYPE = 2


# GlassesSettingsProto
class GlassesSettingsMessageType(IntEnum):
    AUTO_MATIC_SCREEN_ILLUMINATION = 0
    DO_NOT_DISTURB_MODE = 1
    WEAR_DETECTION = 2
    SYSTEM_SOUND = 3
    CONTROL_MUSIC = 4
    GLASSES_OPERATION_GUIDE = 5
    SHOW_OPERATING_INSTRUCTIONS = 6
    CHANGE_GLASSES_NAME = 7
    LONG_PRESS_GO_KEY = 8
    AUTOMATICALLY_TURN_OFF_SCREEN = 9
    SYSTEM_FONT_SIZE = 10
    SYSTEM_LANGUAGE = 11
    SYSTEM_TIME = 12
    APP_SHOW_SETTING = 13
    APP_ORDER_MODEL = 14
    MOBILE_NOTIFY_CIRCULATION_MODEL = 15
    NOTIFY_BROADCAST_MODEL = 16
    FIRMWARE = 17
    FIRMWARE_RESP = 18
    FIRMWARE_INSTALL_COMMAND = 19
    IS_NEED_UPDATE_APP = 20
    VOICE_WAKE_UP = 21
    INDICATOR_LIGHT_ALWAYS_ON = 22
    RESETFACTORY_SETTING = 23
    IOS_ANCS_ENABLE = 24


class GlassesSettingsField(IntEnum):
    MSG_TYPE = 1
    IS_OPEN = 2
    GLASSES_NAME_CHANGE = 3
    TIMESTAMP = 4
    AUTOMATICALLY_TURN_OFF_SCREEN = 5
    SYSTEM_FONT_SIZE = 6
    SYSTEM_LANGUAGE = 7
    SYNCHRONIZE = 8
    APP_SHOW_SETTING = 9
    APP_ORDER_MODEL = 10
    APP_NOTIFICATION_SETTING_MODEL = 11
    FIRMWARE = 12
    FIRMWARE_RESP = 13
    IS_NEED_UPDATE_APP = 14


class ScreenOffTime(IntEnum):
    """AutomaticallyTurnOffScreen.time values (an enum index, NOT raw seconds).

    Hardware-verified on the GO3: setting 5 minutes is TIME_5_MINUTES=3, not 300.
    These are the GO3-supported options (Air3 has more); the seconds each maps to
    are in SCREEN_OFF_SECONDS in messages.py.
    """

    TIME_15_SECONDS = 0
    TIME_30_SECONDS = 1
    TIME_2_MINUTES = 2
    TIME_5_MINUTES = 3
    TIME_1_HOUR = 4


class Language(IntEnum):
    ZH_CN = 0
    ZH_TW = 1
    EN_US = 2
    JA_JP = 3
    KO_KR = 4
    ES_ES = 5
    PT_BR = 6
    FR_FR = 7
    DE_DE = 8
    IT_IT = 9
    TH_TH = 10
    ZH_HK = 11
    RU_RU = 12
    AR_SA = 13
    SV_SE = 14
    ES_MX = 15
    CS_CZ = 16
    TR_TR = 17
    PL_PL = 18
    PT_PT = 19
    MS_MY = 20
    FIL_PH = 21
    ID_ID = 22


# ImgManagerProto
class CameraCommandType(IntEnum):
    ENTER_TAKING_PHOTOS_PAGE = 0
    ENTER_RECORDING_PAGE = 1
    EXIT_TAKING_PHOTOS_PAGE = 2
    EXIT_RECORDING_PAGE = 3
    REQUEST_CAMERA_STATE = 4
    START_TAKING_PHOTO = 5
    START_RECORDING = 6
    STOP_RECORDING = 7


class ImgManagerField(IntEnum):
    MSG_TYPE = 1
    CAMERA_COMMAND_TYPE = 2
    CAMERA_STATE_RESP = 3


class ImgManagerMessageType(IntEnum):
    CAMERA_COMMAND_TYPE = 0
    CAMERA_STATE_RESP = 1


# ControlCommandProto
class CommandType(IntEnum):
    VOLUME_CTRL = 0
    BRIGHTNESS_CTRL = 1
    GET_SN = 2
    CHANGE_MODE = 3
    TOUCH_MODE = 8
    IS_OPEN_MIC = 9
    IS_OPEN_SPK = 10
    IS_OPEN_VOICE = 11
    IS_OPEN_BT = 12
    IS_OPEN_BLE = 13
    IS_OPEN_TP = 14
    IS_OPEN_WEAR = 15
    SCREENSHOT = 18
    MEDIA_HTTP_SERVER_CTRL = 19
    TOUCH_CTRL = 20
    PRODUCT_TEST_CONTROL = 22
    MOUSE_CTRL = 23
    RAY_CTRL = 24
    INPUT_TEXT = 25
    GET_VERSION = 27
    GET_TIMEOUT = 28
    GET_WEAR_DETECTION = 29
    GET_LANGUAGE = 30
    GET_BRIGHTNESS = 31
    GET_VOLUME = 32
    GET_BATTERY = 33
    GET_SCREEN_STATUS = 34
    GET_GLASSES_MODEL = 35
    GET_GLASSES_OTA_STATUS = 36
    GET_RECIVE_MSG_LIGHT = 37
    GET_DISTURB_MODE = 38
    GET_GLASSES_TOUCH_ENABLE = 39
    GET_AI_GOKEY_STATUS = 40
    GET_SYSTEM_FONT_SIZE = 41
    SET_CONTROL_UI_STATE = 42


class ControlCommandField(IntEnum):
    TYPE = 1
    VOLUME_SET = 4
    BRIGHTNESS = 5
    GETSN = 6
    MODE_SET = 7
    TOUCH_SET = 8
    SET_VOICE = 9
    CONTROL_CALL = 11
    MEDIA_HTTP_SERVER = 12
    TOUCH_CTRL = 13
    MOUSE_EVENT = 16
    RAY_EVENT = 17
    INPUT_TEXT_EVENT = 18
    CONTROL_UI_STATE = 19


# MessageStateProto (carried in envelope STATUS field 20)
class WifiStatus(IntEnum):
    WIFI_OPEN_STATUS = 0
    WIFI_CLOSE_STATUS = 1


class MessageStateField(IntEnum):
    SYNCH = 1
    WIFI_DATA = 4
    WIFI_CONTROL = 5
    UNSYNCED_FILE_LIST_REQUEST = 6
    NET_WORK_STATUS = 8
    BLUETOOTH_CONTROL = 10


class WifiControlField(IntEnum):
    WIFI_STATUS = 1


# WifiDataProto: message WifiData { string ssid=1; string pwd=2; uint32
# total_count=3; repeated FileInfo files=4; } carried by MessageState.wifi_data
# (field 4). The app only ever RECEIVES this (glasses SoftAP media-transfer
# credentials); files(4) is left undecoded since no producer here emits it.
class WifiDataField(IntEnum):
    SSID = 1
    PWD = 2
    TOTAL_COUNT = 3
    FILES = 4


class Synchronous(IntEnum):
    START_SYNCH = 0
    STOP_SYNCH = 1
    RESTART_SYNCH = 2
    NOT_PERFORM = 3
    QUERY_SYNCH = 4


class FileModuleType(IntEnum):
    QUERY_IMAGE_DATA = 0
    QUERY_VIDEO_DATA = 1
    QUERY_SPEED_NOTE_DATA = 2
    QUERY_SUPER_RECORD_DATA = 3
    QUERY_ALL_DATA = 4


class UnsyncedFileListRequestField(IntEnum):
    MODULE_TYPE = 1


# SpeechInscriptionProto, the teleprompter surface
class SpeechInscriptionMessageType(IntEnum):
    UPLOAD_PROMPT_DOCUMENT_REQ_TYPE = 1
    REQUEST_PROMPT_STATE = 2
    START_PROMPT_REQ = 3
    PROMPT_SHOW_RESP = 4
    UPDATE_PAGE_TURNING_MODE_TYPE = 5
    SPEECH_PROGRESS_SYNC = 6
    PROMPT_STATE_RESP = 7
    GLASSES_PROMPT_DOCUMENT_RESP = 8
    APP_PROMPT_RESP = 9
    FILE_TRANSFER_TIMEOUT = 10
    RING_GO_KEY_TURN_PAGE_MODE = 11
    PROMPT_COMMANDS_TYPE = 0


class PromptCommandType(IntEnum):
    PREVIOUS_PAGE = 0
    NEXT_PAGE = 1


class SpeechInscriptionField(IntEnum):
    MSG_TYPE = 1
    UPLOAD_PROMPT_DOCUMENT = 2
    START_PROMPT_REQ = 4
    SPEECH_PROGRESS_SYNC = 6
    UPDATE_PAGE_TURNING_MODE = 7
    PROMPT_COMMAND_TYPE = 9
    UPDATE_RING_GO_KEY_TURN_PAGE_MODE = 12


class UpdatePromptDocumentField(IntEnum):
    FILENAME = 1
    FILE_CONTENT = 2
    FILE_CONTENT_MD5 = 3


class StartPromptReqField(IntEnum):
    IS_PROMPT_DEFAULT = 1
    IS_SUPPORT_LANGUAGE_TURN_PAGE = 2
    IS_SUPPORT_LANGUAGE_TURN_PAGE_FUNC = 3
    IS_SPECIAL_FILE = 4


class SpeechProgressSyncField(IntEnum):
    LINE = 1


class UpdatePageTurningModeField(IntEnum):
    IS_TURN_PAGE_AUTO = 1


class UpdateRingGoKeyTurnPageModeField(IntEnum):
    IS_RING_GO_KEY_TURN_PAGE = 1


# NavigationProto
class NavigationMessageType(IntEnum):
    NAVIGATION_GUIDE_INFO = 0
    NAVIGATION_REMAINING_DISTANCE_INFO = 1
    NAVIGATION_IMAGE_INFO = 2
    NAVIGATION_COMMONLY_USED_ADDRESSES = 3
    NAVIGATSIN_START = 4
    NAVIGATSIN_APP_PERMISSION = 5
    NAVIGATION_ROUTE_PLANNING = 6
    NAVIGATION_SELECTED_ROUTE_PLANNING = 7
    NAVIGATSIN_SIMULATE_LOCATION = 8
    NAVIGATION_GAODE_GUIDE_INFO = 9
    NAVIGATION_DESTINATION_ARRIVED = 10
    NAVIGATION_LAT_LON = 11
    NAVIGATION_SENSOR_INFO = 12
    NAVIGATION_STARTING_DIRECTION = 13
    NAVIGATION_LOCATION_PROXY_CONTROL = 14


class NavigationField(IntEnum):
    MSG_TYPE = 1
    NAVIGATION_GUIDE_INFO = 2
    NAVIGATION_REMAINING_DISTANCE_INFO = 3
    NAVIGATION_IMAGE_INFO = 4
    NAVIGATION_COMMONLY_USED_ADDRESSES = 5
    NAVIGATION_START = 6
    NAVIGATION_APP_PERMISSION = 7
    NAVIGATION_ROUTE_PLANNING = 8
    NAVIGATION_SELECTED_ROUTE_PLANNING = 9
    NAVIGATION_SIMULATE_LOCATION = 10
    NAVIGATION_GAODE_GUIDE_INFO = 11
    NAVIGATION_DESTINATION_ARRIVED = 12
    NAVIGATION_LAT_LON = 13
    NAVIGATION_SENSOR_INFO = 14
    NAVIGATION_STARTING_DIRECTION = 15
    NAVIGATION_LOCATION_PROXY_CONTROL = 16


class NavigationGuideType(IntEnum):
    DEPART = 0
    ARRIVE = 1
    LEFT_U_TURN = 2
    SHARP_LEFT_TURN = 3
    LEFT_TURN = 4
    SLIGHT_LEFT_TURN = 5
    CONTINUE_ON = 6
    SLIGHT_RIGHT_TURN = 7
    RIGHT_TURN = 8
    SHARP_RIGHT_TURN = 9
    RIGHT_U_TURN = 10


class NavigationGuideInfoField(IntEnum):
    GUIDE_TYPE = 1
    ROAD_NAME = 2
    DISTANCE = 3
    COUNTRY_CODE = 4


class NavigationDestinationArrivedField(IntEnum):
    NAVIGATION_TOTAL_DISTANCE = 1
    NAVIGATION_TOTAL_TIME = 2
    IMAGE = 3
    COUNTRY_CODE = 4


class NavigationLatLonField(IntEnum):
    # NavigationLatLon carries only longitude + latitude (both double). The
    # altitude/accuracy/speed/bearing/timestamp/provider fields live in the
    # separate NavigationSimulateLocation message, not here.
    LON = 1
    LAT = 2


class NavigationSimulateLocationField(IntEnum):
    LATITUDE = 1
    LONGITUDE = 2
    ALTITUDE = 3
    ACCURACY = 4
    SPEED = 5
    BEARING = 6
    TIMESTAMP = 7
    PROVIDER = 8


class NavigationStartingDirectionField(IntEnum):
    SENSOR_ANGLE = 1


class NavigationRemainingDistanceField(IntEnum):
    REMAINING_DISTANCE = 1
    REMAINING_TIME = 2
    REACH_TIME = 3


class NavigationSpeedField(IntEnum):
    SPEED = 1


# RingSettingsProto
class RingSettingsMessageType(IntEnum):
    RING_OPERATION_GUIDE = 0
    RING_INFO_RESP = 1
    RING_FIRMWARE_VERSION = 2
    RING_BOND_AND_CONNECTED_STATE = 3
    RING_BAT_LEVEL = 4
    RING_FWOTA_START_REQ = 5
    RING_FWOTA_START_RSP = 6
    RING_FWOTA_UPDATE_DATA = 7
    RING_FWOTA_UPDATE_STATUS = 8


class RingSettingsField(IntEnum):
    MSG_TYPE = 1
    RING_INFO_RESP = 2
    RING_FIRMWARE_VERSION = 3
    RING_BOND_AND_CONNECTED_STATE = 4
    RING_BAT_LEVEL = 5
    FWOTA_START_REQ = 6
    FWOTA_START_RSP = 7
    FWOTA_UPDATE_DATA = 8
    FWOTA_UPDATE_STATUS = 9


class RingFwotaStartReqField(IntEnum):
    FIRMWARE_VERSION = 1
    FIRMWARE_SIZE = 2
    FIRMWARE_CRC = 3
    FIRMWARE_PACKET_SIZE = 4


class RingFwotaUpdateDataField(IntEnum):
    BLOCK_IDX = 1
    BLOCK_DATA = 2
    BLOCK_CRC = 3


# BleCentralProto (ring / accessory central: scan, connect, unbind, battery)
class BleCentralMessageType(IntEnum):
    INIT = 0
    SCAN_REQ = 1
    SCAN_RSP = 2
    CONNECT_REQ = 3
    CONNECT_RSP = 4
    UNBIND_REQ = 5
    UNBIND_RSP = 6
    RING_KEY_RRT = 7
    RING_BATTERY_REQ = 8
    RING_BATTERY_RRT = 9
    RING_TOUCH_CTRL = 10
    RING_CONFIG = 11


class BleCentralField(IntEnum):
    MSG_TYPE = 1
    SCAN_REQ = 2
    SCAN_RSP = 3
    CONNECT_REQ = 4
    CONNECT_RSP = 5
    UNBIND_REQ = 6
    UNBIND_RSP = 7
    KEY_REPORT = 8
    BATTERY_REQ = 9
    BATTERY_REPORT = 10
    TOUCH_CTRL = 11
    RING_CONFIG = 12


class BleCentralScanReqField(IntEnum):
    IS_SCAN = 1


class BleCentralConnectReqField(IntEnum):
    MAC = 1


class BleCentralUnbindReqField(IntEnum):
    MAC = 1


class BleCentralBatteryReqField(IntEnum):
    MAC = 1  # RingBatteryReq.mac(1)


class BleScanRspField(IntEnum):
    DEVICE_LIST = 1  # repeated ScanInfo


class ScanInfoField(IntEnum):
    # name/mac are ByteString on the wire but the glasses read them with
    # toStringUtf8, so both carry UTF-8 text (the advert name, the MAC string).
    NAME = 1
    MAC = 2
    RSSI = 3


class BleConnectRspField(IntEnum):
    MAC = 1
    IS_CONNECTED = 2
    IS_BONDED = 3


class BleUnbindRspField(IntEnum):
    MAC = 1
    IS_BONDED = 2


class RingBatteryReportField(IntEnum):
    MAC = 1
    BATTERY_LEVEL = 2


class RingConfigField(IntEnum):
    # Whether the ring's GO-key gestures are passed through to the glasses.
    GO_KEY_SHORT_PRESS = 1
    GO_KEY_DOUBLE_CLICK = 2
    GO_KEY_LONG_PRESS = 3


class RingKeyReportField(IntEnum):
    KEY_CODE = 1
    IS_PRESS = 2
    CLICK_COUNT = 3
    LONG_PRESS_TIME = 4


class RingKeyCode(IntEnum):
    """RingKeyReport.keyCode: the ring's touch/GO-key gesture that fired."""

    INVALID = 0
    TOUCH_SLIDE_LEFT = 1
    TOUCH_SLIDE_RIGHT = 2
    TOUCH_SLIDE_UP = 3
    TOUCH_SLIDE_DOWN = 4
    TOUCH_CLICK_SINGLE = 5
    TOUCH_CLICK_DOUBLE = 6
    TOUCH_LONG_PRESS = 7
    GO_CLICK = 8
    GO_LONG_PRESS = 9


# ImageDataProto (screenshot ack) and ImageModelTypeProto
class ImageDataField(IntEnum):
    TIMESTAMP = 1
    WIDTH = 2
    HEIGHT = 3
    IMAGE_DATA = 4
    IMAGE_TYPE = 5
    IMAGE_IS_RECEIVED = 6


class ImageType(IntEnum):
    # ImageModelTypeProto.ImageModelType (decompile spelling "IAMGE" preserved).
    IAMGE_AR_IDENTIFY = 0
    IAMGE_SPEED_NOTE_IDENTIFY = 1
    IAMGE_SCREENSHOT_IDENTIFY = 2


# GlassOtaProto (documented, guarded; not driven from the CLI)
class OtaMessageType(IntEnum):
    UNKNOWN = 0
    VERSION_INFO = 1
    START_REQUEST = 2
    START_RESPONSE = 3
    DATA_PACKET = 4
    DATA_ACK = 5
    COMPLETE = 6
    DATA_PACKET_LOST_WITH_ID = 7
    DATA_PACKET_LOST_ACK = 8
    UPGRADE_FAILED = 9
    SHOW_OTA_TIP = 10


class OtaField(IntEnum):
    MSG_TYPE = 1
    START_REQUEST = 2
    START_RESPONSE = 3
    DATA_PACKET = 4
    DATA_ACK = 5
    COMPLETE = 6
    SHOW_OTA_TIP = 10


# The glasses-app feature enums (photo translate, voice subtitle, super record,
# speed note, AR identify, notifications) live in enums_apps to keep this file
# under the size ceiling; they are re-exported here so callers keep using
# enums.<Name>.
from .enums_apps import (  # noqa: F401
    AiCallCtrl,
    AppNotificationInfoField,
    ArIdentifyErrorMsg,
    ArIdentifyResponseField,
    ArIdentifyStatus,
    CallType,
    FastSpeedNoteAsrContentField,
    FastSpeedNoteCommand,
    FastSpeedNoteContentField,
    FastSpeedNoteContentType,
    FastSpeedNoteCurrentTimeField,
    FastSpeedNoteExceptionField,
    FastSpeedNoteField,
    FastSpeedNoteMessageType,
    MessageReminderField,
    MessageReminderMessageType,
    PhotoTranslateAckField,
    PhotoTranslateContentField,
    PhotoTranslateField,
    PhotoTranslateInfoField,
    PhotoTranslateMessageType,
    PrepareStartApplicationField,
    PrepareStartModuleResponseField,
    PrepareStartModuleType,
    SuperRecordAsrContentField,
    SuperRecordCommand,
    SuperRecordCurrentTimeField,
    SuperRecordExceptionField,
    SuperRecordField,
    SuperRecordMessageType,
    SuperRecordSettingApp,
    SuperRecordSettingField,
    SuperRecordSettingInfoField,
    VoiceSubtitleAsrContentField,
    VoiceSubtitleCommand,
    VoiceSubtitleExceptionField,
    VoiceSubtitleField,
    VoiceSubtitleMessageType,
)
