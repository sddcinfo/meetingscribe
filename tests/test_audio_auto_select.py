"""``audio_routing.auto_select_speakerphone_route`` - zero-touch mic/sink.

A reimaged appliance has no audio route (the first-touch wizard that
used to seed it was removed). At boot the server auto-selects a detected
USB speakerphone as the meeting mic + room TTS speaker. Idempotent and
non-destructive: never clobbers an operator-set route.
"""

from __future__ import annotations

import pytest

from meeting_scribe.audio import audio_routing


def _sp325_devices() -> dict[str, list[dict]]:
    """A pw-dump-shaped enumeration with one USB SP325 speakerphone
    (combined source + sink on one physical device) plus an unrelated
    HDMI sink that must NOT be chosen as the room speaker."""
    return {
        "sources": [
            {
                "node_name": "alsa_input.usb-Dell_Inc._Dell_SP325_Speakerphone_0-00.pro-input-0",
                "description": "Dell SP325 Speakerphone",
                "device_class": "usb",
                "is_default": True,
            },
            {
                "node_name": "alsa_input.pci-0000_00_1f.3-analog-stereo",
                "description": "Built-in Analog",
                "device_class": "alsa",
                "is_default": False,
            },
        ],
        "sinks": [
            {
                "node_name": "alsa_output.usb-Dell_Inc._Dell_SP325_Speakerphone_0-00.pro-output-0",
                "description": "Dell SP325 Speakerphone",
                "device_class": "usb",
                "is_default": False,
            },
            {
                "node_name": "alsa_output.hdmi-0000_01_00.1",
                "description": "HDMI Output",
                "device_class": "hdmi",
                "is_default": True,
            },
        ],
    }


@pytest.fixture
def patched(monkeypatch):
    """Patch enumeration + stable-id derivation + settings IO; return a
    dict recording the persisted settings updates."""
    saved: dict = {}
    store = {"settings": {}}

    async def _enum():
        return _sp325_devices()

    async def _derive(node_name: str):
        return "usb:dell_inc._dell_sp325_speakerphone_0", {"port": "mono"}

    monkeypatch.setattr(audio_routing, "enumerate_audio_devices", _enum)
    monkeypatch.setattr(audio_routing, "derive_stable_identity_for_node", _derive)

    import meeting_scribe.server_support.settings_store as ss

    monkeypatch.setattr(ss, "_load_settings_override", lambda: dict(store["settings"]))
    monkeypatch.setattr(ss, "_save_settings_override", lambda updates: saved.update(updates))
    return {"saved": saved, "store": store}


@pytest.mark.asyncio
async def test_auto_selects_usb_speakerphone(patched) -> None:
    result = await audio_routing.auto_select_speakerphone_route()
    assert result["applied"] is True
    assert "SP325" in result["mic_node"]
    saved = patched["saved"]
    assert saved[audio_routing.SETTINGS_AUDIO_MEETING_MIC_NODE] == result["mic_node"]
    assert saved[audio_routing.SETTINGS_AUDIO_MEETING_MIC_ACTIVE] is True
    # Room speaker paired to the SAME physical device - never the HDMI sink.
    assert "SP325" in saved[audio_routing.SETTINGS_AUDIO_ROOM_TTS_SINK_NODE]
    assert "hdmi" not in saved[audio_routing.SETTINGS_AUDIO_ROOM_TTS_SINK_NODE]
    # Stable identity persisted for USB-reconnect rebinding.
    assert saved[audio_routing.SETTINGS_AUDIO_MEETING_MIC_STABLE_ID]


@pytest.mark.asyncio
async def test_no_clobber_when_route_already_configured(patched) -> None:
    patched["store"]["settings"] = {
        audio_routing.SETTINGS_AUDIO_MEETING_MIC_NODE: "operator-chosen-node"
    }
    result = await audio_routing.auto_select_speakerphone_route()
    assert result["applied"] is False
    assert result["reason"] == "route_already_configured"
    assert patched["saved"] == {}, "must not write settings when a route exists"


@pytest.mark.asyncio
async def test_no_speakerphone_present(patched, monkeypatch) -> None:
    async def _enum_no_phone():
        return {
            "sources": [
                {
                    "node_name": "alsa_input.pci-0000_00_1f.3-analog-stereo",
                    "description": "Built-in Analog",
                    "device_class": "alsa",
                    "is_default": True,
                }
            ],
            "sinks": [],
        }

    monkeypatch.setattr(audio_routing, "enumerate_audio_devices", _enum_no_phone)
    result = await audio_routing.auto_select_speakerphone_route()
    assert result["applied"] is False
    assert result["reason"] == "no_speakerphone_detected"
    assert patched["saved"] == {}
