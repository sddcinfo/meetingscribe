"""Translation-setting payload with an explicit pickup (ElevocModelId) field.

The inmo driver's ``messages.translation_setting`` builds every field of the
``TranslationSetting`` proto EXCEPT ``mdlId``(7), the ElevocModelId that selects
the mic pickup pattern:

* ``ELEVOC_NON_DIRECTIONAL``(0) = omni, for rooms / meetings.
* ``ELEVOC_DIRECTIONAL``(1)     = beam, for 1:1.

Omni is the proto3 default (0), so the driver's builder already produces the
omni-pickup payload byte-for-byte. We add this thin builder so the pickup is
explicit and switchable without editing the driver: it reuses the driver's own
``Writer`` and enum field numbers, then reconstructs the same envelope the
driver emits. Field 7 (mdlId) is not in the driver's enum, so it is named here
with the decompile reference.

The wire form is DECOMPILE-derived (mdlId is field 7, varint) but the base
``translation_setting`` it mirrors is hardware-validated; see the README.
"""

from __future__ import annotations

from inmo_go3.core import enums as E
from inmo_go3.core.protobuf import Writer

# TranslationSetting.mdlId, TranslationMasterProto: MDL_ID_FIELD_NUMBER = 7.
_MDL_ID_FIELD = 7

# TranslationMasterProto.ElevocModelId values.
ELEVOC_NON_DIRECTIONAL = 0  # omni
ELEVOC_DIRECTIONAL = 1  # beam

_PICKUP_TO_MDL = {
    "omni": ELEVOC_NON_DIRECTIONAL,
    "directional": ELEVOC_DIRECTIONAL,
}


def pickup_mdl_id(pickup: str) -> int:
    """Map a pickup name to its ElevocModelId; raise on anything unexpected."""
    try:
        return _PICKUP_TO_MDL[pickup]
    except KeyError:
        raise ValueError(
            f"pickup must be one of {sorted(_PICKUP_TO_MDL)}, got {pickup!r}"
        ) from None


def translation_setting_with_pickup(
    source_language: str,
    target_language: str,
    *,
    pickup: str = "omni",
    mode: E.TranslationModeType = E.TranslationModeType.SIMULTANEOUS,
    captions: E.GlassesCaptions = E.GlassesCaptions.ALL_DISPLAY,
    online: bool = True,
    self_sound: E.TranslateSelfSound = E.TranslateSelfSound.NOT,
) -> bytes:
    """Build a TranslationSetting envelope with an explicit pickup (mdlId).

    Mirrors ``inmo_go3.core.messages.translation_setting`` field-for-field
    (ascending field order, proto3 omit-default) and appends ``mdlId``(7) when
    the pickup is non-default (directional). For omni the field is omitted,
    which is byte-identical to the driver's own output.
    """
    mdl = pickup_mdl_id(pickup)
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
    if mdl:
        ts.varint(_MDL_ID_FIELD, mdl)
    tm = Writer().message(E.TranslationMasterField.SETTING, ts.to_bytes()).to_bytes()
    envelope = Writer()
    envelope.varint(E.EnvelopeField.MSG_TYPE, int(E.MessageType.TRANSLATION_MASTER))
    envelope.message(E.EnvelopeField.TRANSLATE, tm)
    return envelope.to_bytes()
