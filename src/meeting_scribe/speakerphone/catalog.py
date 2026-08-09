"""Known USB speakerphone catalog.

Keyed by ``"vid:pid"`` strings (lowercase 4-hex-digit each) so the SPA can
render them in URLs/JSON without escaping. Each entry maps to a stable
device profile name + the canonical mapping/LED defaults the
``mapping.py`` module ships when a sidecar JSON is created from scratch.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DeviceProfile:
    """A catalog entry for one VID:PID."""

    vid: int
    pid: int
    name: str
    # input event device whose key codes carry the telephony buttons.
    # On the SP325 this is the device with the "leds" handler in
    # /proc/bus/input/devices.
    telephony_node_hint: str = "telephony"
    # Whether the device's hidraw node carries vendor-page reports that
    # may contain a separate Teams-button bit (decoded at runtime via
    # capture-descriptor). Best-effort flag - defaults to True since most
    # Teams-certified speakerphones do.
    has_vendor_teams_channel: bool = True


# Lowercase "vid:pid" → profile. Add new entries here; the rest of the
# daemon switches behavior off the resolved profile, not the raw IDs.
CATALOG: dict[str, DeviceProfile] = {
    "413c:8223": DeviceProfile(
        vid=0x413C,
        pid=0x8223,
        name="Dell Pro SP325 Speakerphone",
    ),
    # The Dell Pro Plus SL525 (USB-C, shares the SP325 MEMS mic) is a planned
    # second device. It is intentionally NOT listed yet: adding it here without
    # its udev IDs, daemon source-name + wideband branches, and a WirePlumber pin
    # would make it catalog-visible but unusable (no electable mic / no room
    # sink). Add it across all of those together once the physical device is on
    # hand to characterise its USB PID + native capture rate.
}


def vid_pid_key(vid: int, pid: int) -> str:
    """Render a VID:PID pair into the canonical ``"vid:pid"`` form."""
    return f"{vid:04x}:{pid:04x}"


def lookup(vid: int, pid: int) -> DeviceProfile | None:
    """Return the catalog entry for ``vid:pid`` or ``None`` if unknown."""
    return CATALOG.get(vid_pid_key(vid, pid))


def known_vids() -> set[int]:
    """All VIDs the daemon should pay attention to (udev filter)."""
    return {entry.vid for entry in CATALOG.values()}
