"""Generate a 128-byte 1920x1080@60 EDID for the headless GB10 display.

The appliance has no HDMI monitor attached, so the NVIDIA driver otherwise lands
on an unstable default (3840x2160, or 1024x768/640x480 after any mode churn),
all wrong for the browser remote desktop. A synthetic EDID whose native mode is
1080p makes the driver present a stable 1080p on the DFP-0 connector. Emitted at
install time (see `meeting-scribe remote-desktop physical install`) so no binary
blob lives in the repo. Run: `python3 gen_edid.py <output.bin>`.
"""

import sys


def _block18(*parts):
    out = []
    for p in parts:
        out.extend(p)
    if len(out) != 18:
        raise ValueError(f"descriptor block must be 18 bytes, got {len(out)}")
    return out


def build_edid():
    header = [0x00, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x00]
    vendor = [0x31, 0xD8]  # "LNX"
    product = [0x00, 0x00]
    serial = [0x00, 0x00, 0x00, 0x00]
    mfg_date = [0x00, 0x21]  # week 0, year 2023
    version = [0x01, 0x04]  # EDID 1.4
    basic = [0x80, 0x33, 0x1D, 0x78, 0x02]  # digital, image cm, gamma, features
    chroma = [0x0D, 0xC9, 0xA0, 0x57, 0x47, 0x98, 0x27, 0x12, 0x48, 0x4C]
    established = [0x00, 0x00, 0x00]
    standard = [0x01, 0x01] * 8
    # Detailed timing: 1920x1080@60, pixel clock 148.50 MHz.
    dtd = [
        0x02,
        0x3A,
        0x80,
        0x18,
        0x71,
        0x38,
        0x2D,
        0x40,
        0x58,
        0x2C,
        0x45,
        0x00,
        0xFD,
        0x1E,
        0x11,
        0x00,
        0x00,
        0x1E,
    ]
    ranges = _block18(
        [0x00, 0x00, 0x00, 0xFD, 0x00],
        [0x30, 0x4B, 0x1E, 0x50, 0x11, 0x00, 0x0A],
        [0x20, 0x20, 0x20, 0x20, 0x20, 0x20],
    )
    name = list(b"Linux FHD")
    name_field = name + [0x0A] + [0x20] * (13 - len(name) - 1)
    monname = _block18([0x00, 0x00, 0x00, 0xFC, 0x00], name_field)
    dummy = _block18([0x00, 0x00, 0x00, 0x10, 0x00], [0x00] * 13)

    edid = (
        header
        + vendor
        + product
        + serial
        + mfg_date
        + version
        + basic
        + chroma
        + established
        + standard
        + dtd
        + ranges
        + monname
        + dummy
        + [0x00]  # extension count
    )
    if len(edid) != 127:
        raise ValueError(f"EDID body must be 127 bytes before checksum, got {len(edid)}")
    edid.append((256 - (sum(edid) % 256)) % 256)
    return bytes(edid)


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: gen_edid.py <output.bin>")
    data = build_edid()
    with open(sys.argv[1], "wb") as fh:
        fh.write(data)
    print(f"wrote {sys.argv[1]}: {len(data)} bytes, checksum 0x{data[-1]:02X}")


if __name__ == "__main__":
    main()
