"""Bluetooth transport: BlueZ management via bluetoothctl + RFCOMM ch5 socket.

Two things live here because they are the two halves of "talk to the glasses":

1. BlueZ bond lifecycle through bluetoothctl (scan/pair/trust/connect/remove/
   info). The glasses auto-advertise when they have no host; ch5 refuses the
   RFCOMM connection until an encrypted bond exists, so bonding is a hard
   prerequisite, not a nicety.

2. The RFCOMM ch5 control socket. AF_BLUETOOTH is missing from the mise python,
   so when it is absent we shell the socket I/O out to _btworker.py under
   /usr/bin/python3 (which has it). When AF_BLUETOOTH is present we use a direct
   socket. Either way the caller sees the same RfcommConnection interface, and
   importing this module never touches AF_BLUETOOTH (so `inmo --help` and
   `inmo spec dump` work under the mise python with no Bluetooth stack at all).
"""

from __future__ import annotations

import contextlib
import logging
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

from .. import CONTROL_CHANNEL
from . import framing

logger = logging.getLogger(__name__)

SOL_BLUETOOTH = 274
BT_SECURITY = 4
SECURITY_LOW, SECURITY_MEDIUM, SECURITY_HIGH = 1, 2, 3
SYSTEM_PYTHON = "/usr/bin/python3"
_WORKER = str(Path(__file__).resolve().parent / "_btworker.py")


class TransportError(RuntimeError):
    """A Bluetooth transport or bond operation failed."""


# ── RFCOMM control socket ────────────────────────────────────────────────────


class RfcommConnection:
    """Common interface: send(bytes), recv(timeout) -> bytes (b'' on timeout), close()."""

    def send(self, data: bytes) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def recv(self, timeout: float = 2.0) -> bytes:  # pragma: no cover - interface
        raise NotImplementedError

    def close(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def abort(self) -> None:
        """Tear the connection down WITHOUT talking protocol on it.

        ``close`` may exchange a graceful CLOSE with the peer; ``abort`` never
        does. Use it when the connection is wedged (a write blocked in the
        kernel), because the graceful path would itself block waiting on a peer
        that cannot answer. The default is a plain close for transports where
        the two are the same; subclasses override when close would block.
        """
        self.close()

    def __enter__(self) -> RfcommConnection:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class _DirectConnection(RfcommConnection):
    """In-process socket, used when this interpreter has AF_BLUETOOTH."""

    def __init__(self, mac: str, channel: int, security: int) -> None:
        self._sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
        self._sock.setsockopt(SOL_BLUETOOTH, BT_SECURITY, struct.pack("BB", security, 0))
        self._sock.settimeout(15)
        try:
            self._sock.connect((mac, channel))
        except OSError as exc:
            self._sock.close()
            raise TransportError(f"ch{channel} connect to {mac} failed: {exc}") from exc

    def send(self, data: bytes) -> None:
        self._sock.sendall(data)

    def recv(self, timeout: float = 2.0) -> bytes:
        self._sock.settimeout(timeout)
        try:
            return self._sock.recv(65536)
        except TimeoutError:
            return b""

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def abort(self) -> None:
        """Close the socket. Closing an fd another thread is blocked writing on
        makes that write fail (EBADF) instead of hanging forever, which is how a
        wedged ch5 send is unstuck here.
        """
        self.close()


class _WorkerConnection(RfcommConnection):
    """Socket I/O delegated to _btworker.py under the system python."""

    def __init__(self, mac: str, channel: int, security: int) -> None:
        if not Path(SYSTEM_PYTHON).exists():
            raise TransportError(
                f"{SYSTEM_PYTHON} not found; it provides socket.AF_BLUETOOTH which the "
                "current interpreter lacks. Install it or run under a python with AF_BLUETOOTH."
            )
        self._proc = subprocess.Popen(
            [SYSTEM_PYTHON, _WORKER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        reply = self._command(f"CONNECT {mac} {channel} {security}")
        if reply != "OK":
            self.close()
            raise TransportError(f"ch{channel} connect to {mac} failed: {reply.removeprefix('ERR ')}")

    def _command(self, line: str) -> str:
        assert self._proc.stdin and self._proc.stdout
        self._proc.stdin.write(line + "\n")
        self._proc.stdin.flush()
        out = self._proc.stdout.readline()
        return out.rstrip("\n")

    def send(self, data: bytes) -> None:
        reply = self._command("SEND " + data.hex())
        if reply != "OK":
            raise TransportError(f"send failed: {reply.removeprefix('ERR ')}")

    def recv(self, timeout: float = 2.0) -> bytes:
        reply = self._command(f"RECV {int(timeout * 1000)}")
        if reply == "NONE":
            return b""
        if reply.startswith("DATA "):
            return bytes.fromhex(reply[5:])
        raise TransportError(f"recv failed: {reply.removeprefix('ERR ')}")

    def close(self) -> None:
        if self._proc.poll() is None:
            try:
                self._command("CLOSE")
            except (OSError, ValueError):
                pass
        try:
            self._proc.terminate()
        except OSError:
            pass

    def abort(self) -> None:
        """Kill the worker subprocess outright, skipping the CLOSE handshake.

        A worker stuck in a blocking ``sendall`` never reads its stdin and never
        replies, so ``close``'s ``_command("CLOSE")`` would block on the reply
        read. ``kill`` drops the subprocess (and its wedged socket) immediately;
        reaping it then closes the pipe, so an abandoned caller thread blocked in
        ``_command``'s ``readline`` gets EOF and unwinds instead of hanging.
        """
        try:
            self._proc.kill()
        except OSError:
            pass
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            self._proc.wait(timeout=2.0)


def have_af_bluetooth() -> bool:
    return hasattr(socket, "AF_BLUETOOTH")


def open_rfcomm(mac: str, channel: int = CONTROL_CHANNEL, security: int = SECURITY_LOW) -> RfcommConnection:
    """Open the control socket, direct if possible else via the system-python worker.

    ch5 is opened INSECURE (BT_SECURITY_LOW), matching the INMO app, which uses
    `createInsecureRfcommSocketToServiceRecord` on 0x2025
    (BluetoothMultiProfileHelper$connectSPP). At SECURITY_MEDIUM the kernel
    demands an encrypted (bonded) link and ch5 answers ECONNREFUSED whenever the
    device is paired-but-not-bonded (a factory-reset GO3 pairs without storing a
    long-term key), which looks like "the glasses won't connect". LOW needs only
    the ACL link ensure_bond brings up, so a bond is not required.
    """
    if have_af_bluetooth():
        return _DirectConnection(mac, channel, security)
    return _WorkerConnection(mac, channel, security)


# ── High-level framed session ────────────────────────────────────────────────


class Session:
    """A framed control session: builds aa55 frames over an RfcommConnection.

    Owns the per-session packetId counter and the receive resync buffer so
    callers deal in payloads, not wire frames.
    """

    def __init__(self, conn: RfcommConnection, *, mtu: int = framing.DEFAULT_MTU) -> None:
        self.conn = conn
        self.mtu = mtu
        self._packet_id = 0
        self._rx = b""

    def _next_id(self) -> int:
        self._packet_id = (self._packet_id + 1) & 0xFFFF
        return self._packet_id

    def send_payload(self, payload: bytes, *, src: int = framing.SRC_PHONE, dst: int = framing.DST_W337) -> bytes:
        """Frame a protobuf payload (fragmenting if needed) and send it. Returns the raw wire bytes."""
        frames = framing.build_frames(payload, self._next_id(), mtu=self.mtu, src=src, dst=dst)
        wire = b"".join(frames)
        self.conn.send(wire)
        return wire

    def send_frame(self, frame_bytes: bytes) -> None:
        """Send already-framed bytes verbatim (used by `inmo raw`)."""
        self.conn.send(frame_bytes)

    def recv_frames(self, timeout: float = 2.0) -> list[framing.Frame]:
        """Read whatever is available and return the complete frames decoded from it."""
        self._rx += self.conn.recv(timeout)
        out: list[framing.Frame] = []
        consumed = 0
        for frame in framing.iter_frames(self._rx):
            out.append(frame)
            consumed = self._rx.find(framing.MAGIC, consumed)
            consumed = consumed + framing.HEADER_LEN + len(frame.payload) + framing.CRC_LEN
        if out:
            self._rx = self._rx[consumed:]
        return out

    def recv_reply(self, timeout: float = 2.0) -> list[framing.Frame]:
        """Read until a complete frame decodes or the deadline passes.

        RFCOMM is a byte stream: a single recv can deliver only a frame prefix,
        which recv_frames buffers and reports as zero frames. A one-shot
        recv_frames would then look like "no reply" even though the rest of the
        frame is a few milliseconds behind. Keep reading (draining any further
        fragments already pending) until a frame decodes or time runs out.
        """
        deadline = time.monotonic() + timeout
        out: list[framing.Frame] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            frames = self.recv_frames(min(remaining, 0.5))
            if frames:
                out.extend(frames)
            elif out:
                break
        return out

    def recv_raw(self, timeout: float = 2.0) -> bytes:
        return self.conn.recv(timeout)

    def close(self) -> None:
        self.conn.close()

    def abort(self) -> None:
        """Force the underlying connection down without a graceful CLOSE.

        For a wedged session (a ch5 write blocked in the kernel) this is the only
        safe teardown: ``close`` can block talking to a peer that will not answer.
        """
        self.conn.abort()

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def connect(mac: str, *, channel: int = CONTROL_CHANNEL, security: int = SECURITY_LOW, mtu: int = framing.DEFAULT_MTU) -> Session:
    return Session(open_rfcomm(mac, channel, security), mtu=mtu)


def establish(
    mac: str,
    account: str,
    *,
    channel: int = CONTROL_CHANNEL,
    security: int = SECURITY_LOW,
    mtu: int = framing.DEFAULT_MTU,
    reply_timeout: float = 4.0,
    bind_attempts: int = 4,
) -> Session:
    """Bond, open ch5, and run the app-level BIND handshake; return a ready session.

    Opening the socket is not enough to make the GO3 render: the glasses stay on
    the "Please connect to phone" home screen until the host binds at the app
    layer (BleConnectBind{BIND_USERDATA} with a non-empty numeric account; an
    empty account is answered isBound=false errorCode=4 and never binds). Ported
    from the iOS GO3Session.establish sequence, but hardened for an unattended
    sidecar: the bind is RETRIED up to ``bind_attempts`` times, because the
    bind-status reply can lag behind the device-info flood the glasses send on
    connect, and a single late read must never take the lens down. If the bind
    is still not confirmed after the retries, we log and PROCEED best-effort
    rather than raise: a caption send is the real proof of binding and a later
    reconnect re-runs this handshake, so crashing the sidecar would only turn a
    transient miss into a dead lens. This raises only when ch5 itself cannot be
    opened (ensure_bond / connect), i.e. the glasses are genuinely offline.
    """
    if not account:
        raise TransportError(
            "a non-empty numeric bind account is required: the GO3 refuses an empty "
            "account with errorCode 4 and never binds"
        )
    from . import messages

    ensure_bond(mac)
    session = connect(mac, channel=channel, security=security, mtu=mtu)

    def _await_bind_status():
        # Read past the interleaved device-info flood until the next bind-status
        # frame decodes, so a reply is correlated to its own request (a bare drain
        # would misread the bind echo, which can carry an in-progress errorCode).
        deadline = time.monotonic() + reply_timeout
        while time.monotonic() < deadline:
            for frame in session.recv_reply(timeout=min(1.0, max(0.1, deadline - time.monotonic()))):
                parsed = messages.parse_bind_status(frame.payload)
                if parsed is not None:
                    return parsed
        return None

    try:
        session.send_payload(messages.bind_userdata(account))
        _await_bind_status()  # the attempt echo: drained, never classified (per iOS)
        bound = False
        last = None
        for attempt in range(bind_attempts):
            if attempt > 0:
                # Re-assert the bind between reads: a device that genuinely
                # answered not-bound rebinds, and a device whose reply was merely
                # slow just needs another query (this re-bind echo is drained here).
                session.send_payload(messages.bind_userdata(account))
                _await_bind_status()
            session.send_payload(messages.query_bind_state())
            status = _await_bind_status()
            last = messages.classify_bind(status) if status else None
            if last == "bound":
                bound = True
                break
        if not bound:
            # Retrying could not confirm the bind. Do NOT return an unbound
            # session: a write to it would succeed on the wire (ch5 is open) but
            # render nothing, and since the write never wedges the writer would
            # never reconnect, so the lens would sit blank forever. Raise so the
            # caller drops this session and relinks a fresh one (the writer's
            # bounded open/send retry), which self-heals once the device settles.
            logger.warning("GO3 bind not confirmed after %d attempts (last=%s); reconnecting", bind_attempts, last)
            raise TransportError(f"glasses did not bind after {bind_attempts} attempts (last={last})")
        session.send_payload(messages.get_ble_device_sn())
        session.recv_reply(timeout=reply_timeout)
    except Exception:
        with contextlib.suppress(Exception):
            session.close()
        raise
    return session


# ── BlueZ bond lifecycle via bluetoothctl ────────────────────────────────────


def _bluetoothctl(*args: str, timeout: float = 20.0, input_text: str | None = None) -> subprocess.CompletedProcess:
    exe = shutil.which("bluetoothctl")
    if not exe:
        raise TransportError("bluetoothctl not found on PATH (install bluez)")
    return subprocess.run(
        [exe, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        input=input_text,
        check=False,
    )


def _bluetoothctl_checked(*args: str, timeout: float = 20.0) -> str:
    """Run a bluetoothctl mutation and raise TransportError on a nonzero exit.

    bond/pair/connect/disconnect/remove must fail loudly: a script that treats a
    failed bond as success would go on to open ch5 and get ECONNREFUSED, or worse
    act as if a bond exists. The command output is preserved in the error.
    """
    res = _bluetoothctl(*args, timeout=timeout)
    output = (res.stdout + res.stderr).strip()
    if res.returncode != 0:
        raise TransportError(
            f"bluetoothctl {' '.join(args)} failed (exit {res.returncode}): {output or 'no output'}"
        )
    return output


def scan(duration: float = 8.0) -> str:
    """Run a timed discovery and return the discovered-devices listing."""
    exe = shutil.which("bluetoothctl")
    if not exe:
        raise TransportError("bluetoothctl not found on PATH (install bluez)")
    proc = subprocess.Popen([exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        assert proc.stdin
        proc.stdin.write("scan on\n")
        proc.stdin.flush()
        time.sleep(duration)
        proc.stdin.write("scan off\n")
        proc.stdin.write("devices\n")
        proc.stdin.write("quit\n")
        proc.stdin.flush()
        out, _ = proc.communicate(timeout=duration + 10)
        return out
    finally:
        if proc.poll() is None:
            proc.terminate()


def pair(mac: str) -> str:
    """Run `bluetoothctl pair` only. Hangs if mac is already bonded (no
    pairing agent has anything to respond to), so callers that don't already
    know the bond state should go through ensure_bond, not this directly.
    """
    return f"$ bluetoothctl pair {mac}\n{_bluetoothctl_checked('pair', mac)}"


def trust(mac: str) -> str:
    return f"$ bluetoothctl trust {mac}\n{_bluetoothctl_checked('trust', mac)}"


def connect_device(mac: str) -> str:
    return _bluetoothctl_checked("connect", mac, timeout=25.0)


def disconnect(mac: str) -> str:
    return _bluetoothctl_checked("disconnect", mac)


def remove(mac: str) -> str:
    """Remove the bond (unpair). This is how the glasses are freed from a host."""
    return _bluetoothctl_checked("remove", mac)


def info(mac: str) -> str:
    res = _bluetoothctl("info", mac)
    return res.stdout + res.stderr


def is_paired(mac: str) -> bool:
    text = info(mac).lower()
    return "paired: yes" in text or "bonded: yes" in text


def is_connected(mac: str) -> bool:
    return "connected: yes" in info(mac).lower()


# After a `connect` that exits nonzero, poll `Connected` this many times (with
# this delay) before deciding the device is genuinely offline. BlueZ reports the
# ACL link a beat after the command returns, so an immediate check can still read
# "no".
_CONNECT_SETTLE_TRIES = 4
_CONNECT_SETTLE_DELAY_S = 0.5


def _connect_tolerating_partial(mac: str) -> str:
    """Connect, accepting a nonzero exit when the ACL link still came up.

    `bluetoothctl connect` connects every profile the device advertises and
    exits nonzero if any subconnection fails. The GO3 advertises an A2DP sink
    UUID but routes no sink, so `connect` returns `br-connection-unknown` even
    though it brought the ACL link up (`[CHG] ... Connected: yes`). ch5 needs
    only that link, so a post-connect `Connected: yes` is success. A device that
    stays disconnected re-raises, so a genuine failure is still loud.
    """
    try:
        return connect_device(mac)
    except TransportError:
        for _ in range(_CONNECT_SETTLE_TRIES):
            if is_connected(mac):
                return f"$ bluetoothctl connect {mac}\n(ACL link up despite a nonzero exit)"
            time.sleep(_CONNECT_SETTLE_DELAY_S)
        raise


def ensure_bond(mac: str) -> str:
    """Bring the ACL link up so ch5 accepts RFCOMM; a bond is NOT required.

    The insecure ch5 socket needs only the ACL link, not an encrypted bond: the
    GO3 pairs without bonding and answers `createBond`/`bluetoothctl pair` with
    `AuthenticationFailed`. So pairing is BEST-EFFORT here, a failed pair is
    swallowed as long as `Connected: yes` holds, and the old hard-fail on pair
    (which stranded a freshly-reset, unpaired GO3 the sidecar could otherwise
    drive) is gone.

    When the link is already up, only trust is (re)issued: `bluetoothctl connect`
    on an already-connected device renegotiates every profile and can hang, and
    only the RFCOMM socket (opened separately by connect()) is needed once the
    link exists. When a connect IS needed, a nonzero exit that still left the link
    up is tolerated (see :func:`_connect_tolerating_partial`), the GO3's
    A2DP-sinkless `br-connection-unknown` case; a device that stays disconnected
    still raises, so a genuinely offline device is loud.
    """
    steps = []
    if is_connected(mac):
        with contextlib.suppress(TransportError):
            steps.append(trust(mac))
        return "\n".join(steps)
    if not is_paired(mac):
        with contextlib.suppress(TransportError):
            steps.append(pair(mac))
    with contextlib.suppress(TransportError):
        steps.append(trust(mac))
    steps.append(_connect_tolerating_partial(mac))
    return "\n".join(steps)


def diagnostics() -> dict:
    """Report which transport path will be used, for `inmo bt status`/README parity."""
    return {
        "af_bluetooth_in_process": have_af_bluetooth(),
        "current_interpreter": sys.executable,
        "system_python": SYSTEM_PYTHON,
        "system_python_present": Path(SYSTEM_PYTHON).exists(),
        "bluetoothctl": shutil.which("bluetoothctl"),
        "worker": _WORKER,
    }
