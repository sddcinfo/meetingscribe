"""inmo_go3 - control the INMO GO3 AR glasses over Bluetooth Classic RFCOMM.

This package productizes an extensive reverse-engineering effort. The transport
frame, CRC, protobuf primitives, and the bind/translate flow are lifted from
scripts that were verified byte-exact against the real glasses (device under
test MAC 0C:86:29:CB:0C:B0). The rest of the command surface is ported from the
decompiled companion app and is marked untested in the manifest.
"""

__version__ = "0.1.0"

# The one device the reverse-engineering was validated against. Callers pass
# their own MAC; this is only the documented default for convenience.
DEFAULT_MAC = "0C:86:29:CB:0C:B0"

# RFCOMM control channel for the SPP service (SDP UUID 0x2025). ch5 refuses the
# connection unless an encrypted bond already exists.
CONTROL_CHANNEL = 5
