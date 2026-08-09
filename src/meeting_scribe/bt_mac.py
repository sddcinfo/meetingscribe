"""MAC / bluez-sink / device-classification helpers, split out of ``bt.py``.

Pure string helpers for validating and formatting Bluetooth MAC addresses,
deriving the pw-dump sink node name a MAC would resolve to, and classifying
whether a connected device belongs to the glasses ecosystem (so the
room-speakerphone bind-suggestion flow in ``bt.py`` skips it). Split into its
own module purely to keep ``bt.py`` under the repo's 1000-line file ceiling;
these helpers have no dependency on the rest of ``bt.py``.

``BluetoothError`` lives here (rather than in ``bt.py``) because
``_validate_mac`` raises it and moving the function without its exception
type would either duplicate the class or force a circular import back into
``bt.py``. ``bt.py`` re-exports it for backward compatibility.
"""

from __future__ import annotations

import re
from typing import Any


class BluetoothError(RuntimeError):
    """Generic BT operation failure (bluetoothctl returned non-zero)."""


_MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")


def _validate_mac(mac: str) -> str:
    """Reject malformed MACs. ``bluetoothctl`` accepts garbage and
    silently no-ops; better to fail loudly here."""
    if not _MAC_RE.match(mac):
        raise BluetoothError(f"invalid MAC: {mac!r}")
    return mac.upper()


def _mac_to_underscored(mac: str) -> str:
    """``AA:BB:CC:DD:EE:FF`` → ``AA_BB_CC_DD_EE_FF`` (pactl card naming)."""
    return _validate_mac(mac).replace(":", "_")


def _bluez_sink_node_for_mac(mac: str) -> str:
    return f"bluez_output.{_mac_to_underscored(mac)}.1"


def _configured_sink_matches_mac(configured_sink: str, mac: str) -> bool:
    return bool(configured_sink) and _mac_to_underscored(mac) in configured_sink


def _is_glasses_ecosystem_device(device: dict[str, Any], settings: dict[str, Any]) -> bool:
    """True for the glasses or an INMO glasses-ecosystem accessory.

    These are driven by the glasses integration (its own device-scoped A2DP
    sink), not the room-speakerphone bind flow. Once the operator owns all BT
    audio, they show up here too, and without this a connected pair of glasses
    (or the INMO Speaker) would nag the operator with a bind-suggestion to make
    the glasses' own sink the room admin TTS sink.
    """
    from meeting_scribe.audio.audio_routing import SETTINGS_AUDIO_GLASSES_TTS_SINK_NODE

    mac = str(device.get("mac") or "").upper()
    glasses_sink = str(settings.get(SETTINGS_AUDIO_GLASSES_TTS_SINK_NODE) or "")
    if glasses_sink and _configured_sink_matches_mac(glasses_sink, mac):
        return True
    return str(device.get("name") or "").strip().upper().startswith("INMO")
