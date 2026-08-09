"""Discover and follow the active seat0 X display for physical remote desktop.

Physical mode captures the REAL seat0 console (the GDM greeter, then whatever
user session you log into through the browser), unlike the sandbox mode which
owns a throwaway ``Xvfb :99``.

The only privileged part of physical mode lives here: a small ROOT helper (the
:func:`publish_loop`) resolves the currently-active seat0 X display and copies
the active Xorg's MIT-MAGIC-COOKIE into an ``ms-remote``-readable runtime file,
so the WebRTC/GStreamer/XTEST stream daemon can attach while staying
unprivileged. The X socket is world-connectable, so holding the copied cookie is
enough to both capture and inject. The helper re-publishes on a greeter to
session handoff (and a ``:0`` to ``:1`` change), which is how the browser viewer
follows you into your session after you type the password.

Pure stdlib so it runs under the system ``/usr/bin/python3`` the daemon uses.
Display readiness is validated with ``xdpyinfo`` (x11-utils), which the box
already ships and the sandbox unit already relies on in its ExecStartPre.
"""

from __future__ import annotations

import grp
import hashlib
import logging
import os
import pwd
import subprocess
import sys
import time

logger = logging.getLogger(__name__)

RUNTIME_DIR = "/run/ms-remote-physical"
DISPLAY_FILE = os.path.join(RUNTIME_DIR, "display")
XAUTH_FILE = os.path.join(RUNTIME_DIR, "Xauthority")
_REMOTE_USER = "ms-remote"
_POLL_INTERVAL_S = 2.0
_LOGINCTL_TIMEOUT_S = 5.0


class NotReady(Exception):
    """No usable seat0 X display right now (transient during boot/handoff)."""


class Unsupported(Exception):
    """The active session is one we cannot capture (e.g. Wayland)."""


def _run(argv: list[str], timeout: float = _LOGINCTL_TIMEOUT_S) -> str | None:
    """Run a command, return stripped stdout, or None on any failure."""
    try:
        out = subprocess.run(  # noqa: S603
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    # Single broad except on purpose: this module runs under the system python
    # 3.12, but ruff (target 3.14) rewrites a multi-type `except (A, B)` to the
    # PEP 758 paren-free form, which is a SyntaxError on 3.12. See stream.py.
    except Exception:
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip()


def _active_session() -> str | None:
    return _run(["loginctl", "show-seat", "seat0", "--property=ActiveSession", "--value"]) or None


def _session_props(session: str) -> dict[str, str]:
    """Parse the seat0 session's key properties into a dict (empty on failure)."""
    raw = _run(
        [
            "loginctl",
            "show-session",
            session,
            "-p",
            "Active",
            "-p",
            "Type",
            "-p",
            "Leader",
            "-p",
            "Display",
            "-p",
            "User",
            "-p",
            "VTNr",
        ]
    )
    props: dict[str, str] = {}
    if not raw:
        return props
    for line in raw.splitlines():
        key, _, value = line.partition("=")
        props[key.strip()] = value.strip()
    return props


def _iter_pids() -> list[int]:
    pids: list[int] = []
    for name in os.listdir("/proc"):
        if name.isdigit():
            pids.append(int(name))
    return pids


def _proc_argv(pid: int) -> list[str]:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            raw = fh.read()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\x00") if part]


def _proc_ppid(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            data = fh.read()
    except OSError:
        return None
    # comm (field 2) is parenthesized and may contain spaces/parens, so split
    # after the final ')': the remainder is "state ppid ...".
    close = data.rfind(")")
    if close < 0:
        return None
    fields = data[close + 1 :].split()
    if len(fields) < 2:
        return None
    try:
        return int(fields[1])
    except ValueError:
        return None


def _proc_comm(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _proc_environ(pid: int) -> dict[str, str]:
    """Read a process environment (root-only for other users' processes)."""
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            raw = fh.read()
    except OSError:
        return {}
    env: dict[str, str] = {}
    for part in raw.split(b"\x00"):
        if not part:
            continue
        key, _, value = part.partition(b"=")
        env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


def _xorg_processes() -> list[tuple[int, str | None, str | None]]:
    """Return (pid, auth_path, vt_arg) for each running Xorg."""
    found: list[tuple[int, str | None, str | None]] = []
    for pid in _iter_pids():
        argv = _proc_argv(pid)
        if not argv:
            continue
        exe = os.path.basename(argv[0])
        if exe != "Xorg" and not argv[0].endswith("/Xorg"):
            continue
        auth = None
        vt = None
        for i, tok in enumerate(argv):
            if tok == "-auth" and i + 1 < len(argv):
                auth = argv[i + 1]
            elif tok.startswith("vt") and tok[2:].isdigit():
                vt = tok
        found.append((pid, auth, vt))
    return found


def _file_uid(path: str) -> int | None:
    try:
        return os.stat(path).st_uid
    except OSError:
        return None


def _select_xorg_auth(session_uid: int | None, vtnr: str | None) -> str | None:
    """Pick the active seat's Xorg -auth path, disambiguating when several run."""
    procs = [p for p in _xorg_processes() if p[1]]
    if not procs:
        return None
    if len(procs) == 1:
        return procs[0][1]
    if session_uid is not None:
        by_uid = [p for p in procs if _file_uid(p[1] or "") == session_uid]
        if len(by_uid) == 1:
            return by_uid[0][1]
    if vtnr:
        want = f"vt{vtnr}"
        by_vt = [p for p in procs if p[2] == want]
        if len(by_vt) == 1:
            return by_vt[0][1]
    return procs[0][1]


def _display_from_sockets(session_uid: int | None) -> str | None:
    """Derive the display from the X11 sockets, using the owner uid to break ties."""
    try:
        names = [n for n in os.listdir("/tmp/.X11-unix") if n.startswith("X")]  # noqa: S108
    except OSError:
        return None
    displays = []
    for name in names:
        num = name[1:]
        if num.isdigit():
            displays.append((f":{num}", _file_uid(f"/tmp/.X11-unix/{name}")))  # noqa: S108
    if len(displays) == 1:
        return displays[0][0]
    if session_uid is not None:
        owned = [d for d, uid in displays if uid == session_uid]
        if len(owned) == 1:
            return owned[0]
    return None


def _children(leader: int) -> list[int]:
    """Breadth-first descendants of a process leader."""
    parents: dict[int, int] = {}
    for pid in _iter_pids():
        ppid = _proc_ppid(pid)
        if ppid is not None:
            parents[pid] = ppid
    out: list[int] = []
    frontier = [leader]
    seen = {leader}
    while frontier:
        nxt: list[int] = []
        for pid in _iter_pids():
            ppid = parents.get(pid)
            if ppid in frontier and pid not in seen:
                seen.add(pid)
                out.append(pid)
                nxt.append(pid)
        frontier = nxt
    return out


def _display_from_environ(leader: int) -> tuple[str | None, str | None]:
    """Last-resort: read DISPLAY/XAUTHORITY from the session's own processes.

    Only works when this helper can read the target processes' environ (root for
    a different user's session), so it is a fallback behind the /proc-cmdline and
    socket paths.
    """
    candidates = _children(leader)
    candidates.sort(key=lambda p: 0 if _proc_comm(p) in ("gnome-shell", "gnome-session-b") else 1)
    for pid in candidates:
        env = _proc_environ(pid)
        display = env.get("DISPLAY")
        xauth = env.get("XAUTHORITY")
        if display and xauth:
            return display, xauth
    return None, None


def resolve_active_x() -> tuple[str, str]:
    """Return (display, source_xauthority) for the active seat0 X session.

    ``source_xauthority`` is the real Xorg's cookie file (owned by gdm or the
    logged-in user); the caller copies it for the unprivileged daemon. Raises
    :class:`NotReady` when nothing is usable yet and :class:`Unsupported` for a
    Wayland session.
    """
    session = _active_session()
    if not session:
        raise NotReady("no active seat0 session")
    props = _session_props(session)
    if props.get("Active") != "yes":
        raise NotReady(f"session {session} not active")
    if props.get("Type") == "wayland":
        raise Unsupported("active session is Wayland; physical capture needs X11")

    uid_str = props.get("User") or ""
    session_uid = int(uid_str) if uid_str.isdigit() else None
    leader_str = props.get("Leader") or ""
    leader = int(leader_str) if leader_str.isdigit() else None

    auth = _select_xorg_auth(session_uid, props.get("VTNr"))
    display = props.get("Display") or _display_from_sockets(session_uid)

    if (not display or not auth) and leader is not None:
        env_display, env_auth = _display_from_environ(leader)
        display = display or env_display
        auth = auth or env_auth

    if not display or not auth:
        raise NotReady("could not resolve both DISPLAY and XAUTHORITY yet")
    return display, auth


def validate(display: str, xauthority: str, timeout: float = 4.0) -> bool:
    """True when an X client can attach to (display, xauthority) right now."""
    env = {**os.environ, "DISPLAY": display, "XAUTHORITY": xauthority}
    try:
        rc = subprocess.run(
            ["xdpyinfo"],  # noqa: S607
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        ).returncode
    # Single broad except: see the _run note above (3.12 runtime vs ruff 3.14).
    except Exception:
        return False
    return rc == 0


def read_published() -> tuple[str | None, str | None]:
    """Read the display + copied-cookie path the helper published, if any."""
    try:
        with open(DISPLAY_FILE, encoding="utf-8") as fh:
            display = fh.read().strip()
    except OSError:
        return None, None
    if not display or not os.path.exists(XAUTH_FILE):
        return None, None
    return display, XAUTH_FILE


def _remote_ids() -> tuple[int, int]:
    pw = pwd.getpwnam(_REMOTE_USER)
    gid = grp.getgrnam(_REMOTE_USER).gr_gid if _has_group(_REMOTE_USER) else pw.pw_gid
    return pw.pw_uid, gid


def _has_group(name: str) -> bool:
    try:
        grp.getgrnam(name)
    except KeyError:
        return False
    return True


def _atomic_write(path: str, data: bytes, mode: int, uid: int, gid: int) -> None:
    """Write data to path atomically with the given ownership and mode."""
    tmp = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(tmp, mode)
    try:
        os.chown(tmp, uid, gid)
    except PermissionError:
        os.unlink(tmp)
        raise
    os.replace(tmp, path)


def _publish(display: str, source_auth: str, uid: int, gid: int) -> None:
    """Copy the active cookie + display into the ms-remote-readable runtime dir."""
    os.makedirs(RUNTIME_DIR, mode=0o755, exist_ok=True)
    with open(source_auth, "rb") as fh:
        cookie = fh.read()
    _atomic_write(XAUTH_FILE, cookie, 0o600, uid, gid)
    _atomic_write(DISPLAY_FILE, (display + "\n").encode("utf-8"), 0o644, uid, gid)


def _clear_published() -> None:
    for path in (DISPLAY_FILE, XAUTH_FILE):
        try:
            os.unlink(path)
        except OSError:
            pass


def _source_fingerprint(display: str, source_auth: str) -> str:
    """A key that changes when the display, cookie path, or cookie bytes change.

    The cookie-bytes hash is load-bearing: a GDM greeter restart reuses the same
    auth path with a fresh cookie, and only re-hashing catches that.
    """
    try:
        with open(source_auth, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        digest = "missing"
    return f"{display}|{source_auth}|{digest}"


def publish_loop(interval: float = _POLL_INTERVAL_S) -> None:
    """Root helper: keep the runtime dir pointed at the active seat0 display."""
    uid, gid = _remote_ids()
    last = None
    while True:
        try:
            display, source_auth = resolve_active_x()
        except Unsupported as exc:
            if last is not None:
                logger.error("%s; clearing published display", exc)
                _clear_published()
                last = None
            time.sleep(interval)
            continue
        except NotReady as exc:
            logger.debug("seat0 display not ready: %s", exc)
            time.sleep(interval)
            continue
        fingerprint = _source_fingerprint(display, source_auth)
        if fingerprint != last:
            if validate(display, source_auth):
                try:
                    _publish(display, source_auth, uid, gid)
                except OSError:
                    logger.exception("failed to publish seat0 cookie")
                else:
                    logger.info("published seat0 display %s (auth %s)", display, source_auth)
                    last = fingerprint
            else:
                logger.debug("display %s not answering yet; retrying", display)
        time.sleep(interval)


def wait_display(timeout: float = 30.0) -> bool:
    """Block until the published display answers xdpyinfo, or the timeout lapses."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        display, xauth = read_published()
        if display and xauth and validate(display, xauth):
            return True
        time.sleep(0.5)
    return False


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s remote-physical-auth: %(message)s"
    )
    if "--wait-display" in sys.argv[1:]:
        sys.exit(0 if wait_display() else 1)
    publish_loop()


if __name__ == "__main__":
    main()
