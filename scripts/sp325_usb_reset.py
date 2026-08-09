#!/usr/bin/env python3
"""Power-cycle the SP325 over USB without unplugging it.

Deauthorizes then re-authorizes the SP325's USB device via sysfs, which forces a
full re-enumerate - the software equivalent of a physical unplug/replug. Used to
recover the device into a clean state during button debugging (the vendor call
button can stop reporting after repeated wideband detach/reattach cycles).

Run as root (writes /sys/bus/usb/devices/<busid>/authorized):

    sudo mise exec -- python scripts/sp325_usb_reset.py

Finds the device by VID:PID (413c:8223), so it works regardless of which port /
busid it currently enumerates on.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

_VID = "413c"
_PID = "8223"


def _find_sp325_busid() -> str | None:
    """Return the USB busid (e.g. '3-1') of the SP325, or None."""
    for dev in sorted(Path("/sys/bus/usb/devices").glob("*")):
        vid = dev / "idVendor"
        pid = dev / "idProduct"
        if not vid.exists() or not pid.exists():
            continue
        try:
            if vid.read_text().strip().lower() == _VID and pid.read_text().strip().lower() == _PID:
                return dev.name
        except OSError:
            continue
    return None


def main() -> int:
    busid = _find_sp325_busid()
    if busid is None:
        print(f"SP325 ({_VID}:{_PID}) not found on the USB bus", file=sys.stderr)
        return 2
    authorized = Path("/sys/bus/usb/devices") / busid / "authorized"
    print(f"SP325 at busid {busid}; toggling {authorized} ...")
    try:
        authorized.write_text("0")
        time.sleep(1.5)
        authorized.write_text("1")
    except PermissionError:
        print("permission denied - run with sudo", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"reset failed: {e}", file=sys.stderr)
        return 1
    print("SP325 re-enumerate triggered (deauthorize -> reauthorize); give it ~5s to settle.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
