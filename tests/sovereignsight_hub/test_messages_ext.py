"""Pickup (ElevocModelId / mdlId=7) encoding against the inmo driver baseline.

Requires the inmo driver (skipped if unavailable). Omni is the proto3 default so
it must be byte-identical to the driver's own translation_setting; directional
appends field 7 = 1.
"""

from __future__ import annotations

import pytest

pytest.importorskip("inmo_go3")

from inmo_go3.core import messages
from sovereignsight_hub.messages_ext import (
    ELEVOC_DIRECTIONAL,
    ELEVOC_NON_DIRECTIONAL,
    pickup_mdl_id,
    translation_setting_with_pickup,
)


def test_omni_is_byte_identical_to_driver():
    mine = translation_setting_with_pickup("en", "ja", pickup="omni")
    theirs = messages.translation_setting("en", "ja")
    assert mine == theirs


def test_directional_appends_mdl_id_field_7():
    mine = translation_setting_with_pickup("en", "ja", pickup="directional")
    theirs = messages.translation_setting("en", "ja")
    assert mine != theirs
    # Field 7, wire type 0 (varint), value 1: tag byte (7<<3)=0x38, then 0x01.
    assert mine.endswith(bytes([0x38, 0x01]))
    # mdlId is the only difference: dropping the trailing 2 bytes recovers the
    # driver's omni bytes wrapped in longer nested lengths, so the omni output
    # is strictly shorter by exactly the 2-byte field.
    assert len(mine) == len(theirs) + 2


def test_pickup_mapping_values():
    assert pickup_mdl_id("omni") == ELEVOC_NON_DIRECTIONAL == 0
    assert pickup_mdl_id("directional") == ELEVOC_DIRECTIONAL == 1


def test_pickup_invalid_rejected():
    with pytest.raises(ValueError):
        pickup_mdl_id("sideways")
