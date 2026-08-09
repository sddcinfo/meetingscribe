"""Live USB-speakerphone presence detection and device-node discovery.

Walks ``/sys/bus/hid/devices`` to answer two questions:

* which catalog speakerphones the kernel currently sees
  (:func:`list_present_device_keys`, used by the admin Hardware tab), and
* the concrete event*/hidraw* node paths for a given device, used by the
  listener daemon to attach (``_scan_for_device`` and friends, split out of
  ``daemon.py`` to keep that module under the 1000-line ceiling).

Read-only and stateless; safe to call from any request handler.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from meeting_scribe.speakerphone.catalog import CATALOG, vid_pid_key

_HID_ROOT = Path("/sys/bus/hid/devices")


def list_present_device_keys() -> list[str]:
    """Return catalog keys for speakerphones the kernel currently sees.

    Returns the subset of ``CATALOG`` whose VID:PID has a matching HID
    instance under ``/sys/bus/hid/devices``. Order is deterministic
    (sorted) so the rendered list is stable across polls.

    Sandbox / non-Linux fallbacks: returns ``[]`` when sysfs isn't
    mounted (e.g. CI containers, macOS dev boxes). The admin UI handles
    the empty list as "no devices detected".
    """
    if not _HID_ROOT.is_dir():
        return []
    present: set[str] = set()
    catalog_pairs = {(p.vid, p.pid) for p in CATALOG.values()}
    for entry in _HID_ROOT.iterdir():
        try:
            uevent = (entry / "uevent").read_text()
        except OSError:
            continue
        hid_id = next(
            (ln for ln in uevent.splitlines() if ln.startswith("HID_ID=")),
            "",
        )
        if not hid_id:
            continue
        try:
            _bus, vid_s, pid_s = hid_id.split("=", 1)[1].split(":")
            vid = int(vid_s, 16)
            pid = int(pid_s, 16)
        except ValueError, IndexError:
            continue
        if (vid, pid) in catalog_pairs:
            present.add(vid_pid_key(vid, pid))
    return sorted(present)


async def _wait_for_child_nodes(
    target_vid: int,
    target_pid: int,
    *,
    timeout_s: float = 5.0,
    poll_ms: int = 200,
) -> tuple[Path, Path] | None:
    """Look for the matching event* + hidraw* nodes for this device.

    Retries up to ``timeout_s`` seconds because the kernel can emit the
    USB-level add event before the event/hidraw children are populated.
    Returns ``(evdev_path, hidraw_path)`` on success, ``None`` on
    timeout.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        evdev_path, hidraw_path = _scan_for_device(target_vid, target_pid)
        if evdev_path is not None and hidraw_path is not None:
            return evdev_path, hidraw_path
        await asyncio.sleep(poll_ms / 1000.0)
    return None


def _find_consumer_event_path(device_key: str) -> Path | None:
    """Locate the consumer-page event* node for ``device_key`` (vid:pid).

    Mirrors ``_scan_for_device`` but picks the input that has
    ``EV_KEY`` set and ``EV_LED`` *not* set (the consumer-control
    child - Vol+/Vol-/Mute keys live here). Returns ``None`` if no
    matching node can be found.
    """
    try:
        vid_s, pid_s = device_key.split(":")
        vid = int(vid_s, 16)
        pid = int(pid_s, 16)
    except ValueError, AttributeError:
        return None

    hid_root = Path("/sys/bus/hid/devices")
    if not hid_root.is_dir():
        return None
    for entry in hid_root.iterdir():
        try:
            uevent = (entry / "uevent").read_text()
        except OSError:
            continue
        line = next(
            (ln for ln in uevent.splitlines() if ln.startswith("HID_ID=")),
            "",
        )
        try:
            _bus, hid_vid_s, hid_pid_s = line.split("=", 1)[1].split(":")
            hid_vid = int(hid_vid_s, 16)
            hid_pid = int(hid_pid_s, 16)
        except ValueError, IndexError:
            continue
        if (hid_vid, hid_pid) != (vid, pid):
            continue
        input_dir = entry / "input"
        if not input_dir.is_dir():
            continue
        for inp in sorted(input_dir.iterdir()):
            if not inp.name.startswith("input"):
                continue
            try:
                ev_hex = (inp / "capabilities" / "ev").read_text().strip()
                ev_mask = int(ev_hex, 16)
            except OSError, ValueError:
                continue
            # Want EV_KEY (bit 1 = 0x02), do NOT want EV_LED (bit 17 = 0x20000).
            if not (ev_mask & 0x02):
                continue
            if ev_mask & 0x20000:
                continue
            for ev in inp.iterdir():
                if ev.name.startswith("event"):
                    return Path("/dev/input") / ev.name
    return None


def _guess_pipewire_source_name(device_key: str) -> str | None:
    """Map a catalog key (``vid:pid``) to the canonical PipeWire source name.

    PipeWire's ALSA naming convention for pro-audio sources is
    ``alsa_input.usb-<vendor>_<product>_<serial>-00.pro-input-0``.
    The serial comes from the device's iSerial descriptor - for the
    SP325 it's a fixed 16-zero string; future devices in the catalog
    may need a smarter lookup.

    Returns ``None`` when we don't have a known mapping; the compliance
    probe skips with a logged note in that case.
    """
    # Canonical name for the SP325. Confirmed against live ``pw-cli info``.
    if device_key == "413c:8223":
        return "alsa_input.usb-Dell_Inc._Dell_SP325_Speakerphone_0000000000000000-00.pro-input-0"
    return None


def _scan_for_device(vid: int, pid: int) -> tuple[Path | None, Path | None]:
    """Find the telephony event* + hidraw* nodes for a given VID:PID.

    Walks /sys to identify the right children. Telephony input is
    detected via the presence of an ``leds`` subdir (matches the SP325
    canonical layout where the telephony device has its own LED
    output report).
    """
    evdev_path: Path | None = None
    hidraw_path: Path | None = None
    # Find HID instances under /sys/bus/hid/devices/
    hid_root = Path("/sys/bus/hid/devices")
    if not hid_root.is_dir():
        return None, None
    for entry in hid_root.iterdir():
        try:
            uevent = (entry / "uevent").read_text()
        except OSError:
            continue
        if "HID_ID=" not in uevent:
            continue
        # HID_ID reads "<bus>:<vid>:<pid>"
        line = next(
            (ln for ln in uevent.splitlines() if ln.startswith("HID_ID=")),
            "",
        )
        try:
            _bus, hid_vid_s, hid_pid_s = line.split("=", 1)[1].split(":")
            hid_vid = int(hid_vid_s, 16)
            hid_pid = int(hid_pid_s, 16)
        except ValueError, IndexError:
            continue
        if (hid_vid, hid_pid) != (vid, pid):
            continue
        # Look for a hidraw subdir.
        hidraw_dir = entry / "hidraw"
        if hidraw_dir.is_dir():
            for raw in hidraw_dir.iterdir():
                hidraw_path = Path("/dev") / raw.name
                break
        # Find the input/event* node with LED capabilities (the
        # telephony page child). The telephony input device has
        # ``EV_LED`` (bit 17 = 0x20000) set in its ``capabilities/ev``
        # bitmap because the same HID Report ID 5 carries both button
        # inputs and LED outputs - that's how we tell it apart from
        # the consumer-page input (volume keys) and the vendor-page
        # inputs. There is NO sysfs "leds" subdirectory; the LED
        # capability is exposed only via the event bitmap.
        input_dir = entry / "input"
        if input_dir.is_dir():
            for inp in sorted(input_dir.iterdir()):
                if not inp.name.startswith("input"):
                    continue
                try:
                    ev_hex = (inp / "capabilities" / "ev").read_text().strip()
                    ev_mask = int(ev_hex, 16)
                except OSError, ValueError:
                    continue
                # EV_LED is bit 17 (0x20000). Only the telephony
                # input has it set.
                if not (ev_mask & 0x20000):
                    continue
                for ev in inp.iterdir():
                    if ev.name.startswith("event"):
                        evdev_path = Path("/dev/input") / ev.name
                        break
                if evdev_path is not None:
                    break
        if evdev_path and hidraw_path:
            return evdev_path, hidraw_path
    return evdev_path, hidraw_path
