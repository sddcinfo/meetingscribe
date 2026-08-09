"""Stdlib-only RFCOMM worker, executed under the system python.

The mise-managed python lacks socket.AF_BLUETOOTH, so BT socket I/O cannot run
in-process. transport.py spawns this file with /usr/bin/python3 (which does have
AF_BLUETOOTH) and drives it over a line protocol on stdin/stdout:

    CONNECT <mac> <channel> <security>   -> OK | ERR <message>
    SEND <hex>                           -> OK | ERR <message>
    RECV <timeout_ms>                    -> DATA <hex> | NONE | ERR <message>
    CLOSE                                -> OK, then the worker exits

Everything is line-oriented ASCII (payloads hex-encoded), so no framing games
on the pipe. This file imports nothing from the rest of the package on purpose:
it must run standalone under an interpreter that has never seen inmo_go3.
"""

import socket
import struct
import sys

SOL_BLUETOOTH = 274
BT_SECURITY = 4
RECV_CHUNK = 65536


def _reply(line):
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def main():
    sock = None
    for raw in sys.stdin:
        line = raw.rstrip("\n")
        if not line:
            continue
        parts = line.split(" ")
        cmd = parts[0].upper()
        try:
            if cmd == "CONNECT":
                mac, channel, security = parts[1], int(parts[2]), int(parts[3])
                sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
                sock.setsockopt(SOL_BLUETOOTH, BT_SECURITY, struct.pack("BB", security, 0))
                sock.settimeout(15)
                sock.connect((mac, channel))
                _reply("OK")
            elif cmd == "SEND":
                if sock is None:
                    _reply("ERR not connected")
                    continue
                sock.sendall(bytes.fromhex(parts[1]))
                _reply("OK")
            elif cmd == "RECV":
                if sock is None:
                    _reply("ERR not connected")
                    continue
                timeout_ms = int(parts[1]) if len(parts) > 1 else 1000
                sock.settimeout(max(0.0, timeout_ms / 1000.0))
                try:
                    data = sock.recv(RECV_CHUNK)
                    _reply("DATA " + data.hex() if data else "NONE")
                except (TimeoutError, BlockingIOError):
                    # A zero/near-zero timeout puts the socket in non-blocking
                    # mode, so an empty read raises EAGAIN (BlockingIOError) rather
                    # than TimeoutError. Both mean "no data right now", which the
                    # RfcommConnection contract reports as NONE, not an error.
                    _reply("NONE")
            elif cmd == "CLOSE":
                if sock is not None:
                    sock.close()
                    sock = None
                _reply("OK")
                return
            else:
                _reply("ERR unknown command " + cmd)
        except OSError as exc:
            _reply("ERR " + str(exc).replace("\n", " "))
    if sock is not None:
        sock.close()


if __name__ == "__main__":
    main()
