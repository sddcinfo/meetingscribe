"""The BT bind-suggestion flow must skip glasses-ecosystem devices.

Once the operator owns all Bluetooth audio, the glasses and the INMO Speaker
show up among the connected audio sinks. They belong to the glasses integration
(its own device-scoped sink), so ``reconcile_connected_audio_outputs`` must not
raise a room-speakerphone bind suggestion for them.
"""

from meeting_scribe.bt import _is_glasses_ecosystem_device


def test_skips_the_configured_glasses_sink_by_mac():
    settings = {"audio_glasses_tts_sink_node": "bluez_output.0C_86_29_CB_0C_B0.1"}
    device = {"mac": "0C:86:29:CB:0C:B0", "name": "INMO GO3 0CB0"}
    assert _is_glasses_ecosystem_device(device, settings) is True


def test_skips_an_inmo_named_accessory_even_without_a_configured_sink():
    device = {"mac": "41:42:F3:DA:C7:10", "name": "INMO Speaker"}
    assert _is_glasses_ecosystem_device(device, {}) is True


def test_does_not_skip_a_real_room_speakerphone():
    device = {"mac": "AA:BB:CC:DD:EE:FF", "name": "Poly Sync 20"}
    assert _is_glasses_ecosystem_device(device, {}) is False


def test_does_not_skip_when_mac_and_name_are_unknown():
    assert _is_glasses_ecosystem_device({"mac": "AA:BB:CC:DD:EE:FF"}, {}) is False
