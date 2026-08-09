"""Supervise a headless X11 session for the remote desktop.

Starts ``Xvfb`` on a virtual display (pure in-memory framebuffer - no
DRM/KMS, so it can never steal the cage HDMI kiosk's DRM master) plus a
lightweight window manager, waits until the display answers, then blocks
supervising both until SIGTERM. The stream service depends on this unit
and re-probes the display in its own ExecStartPre, so readiness is
enforced on both sides.

Run as the unprivileged ``ms-remote`` user via the system python. Config
comes from the environment (set by the systemd unit):
    DISPLAY                  e.g. ":99"
    XAUTHORITY               cookie file in the unit's RuntimeDirectory
    SCRIBE_REMOTE_RESOLUTION e.g. "1920x1080"
    SCRIBE_REMOTE_WM         window-manager argv[0] (default "openbox")
"""

from __future__ import annotations

import logging
import os
import secrets
import signal
import subprocess
import sys
import time
from typing import Any

logger = logging.getLogger(__name__)

_DISPLAY = os.environ.get("DISPLAY", ":99")
_XAUTHORITY = os.environ.get("XAUTHORITY", "/run/meeting-scribe-remote/Xauthority")
_RESOLUTION = os.environ.get("SCRIBE_REMOTE_RESOLUTION", "1920x1080")
_WM = os.environ.get("SCRIBE_REMOTE_WM", "openbox")
_READY_TIMEOUT_S = 15.0


def _env() -> dict[str, str]:
    return {**os.environ, "DISPLAY": _DISPLAY, "XAUTHORITY": _XAUTHORITY}


def _wait_for_display(timeout_s: float) -> bool:
    """Poll ``xdpyinfo`` until the X display answers or the timeout lapses."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        rc = subprocess.run(
            ["xdpyinfo"],  # noqa: S607
            env=_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        if rc == 0:
            return True
        time.sleep(0.25)
    return False


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s remote-x: %(message)s"
    )

    # Clear a stale lock/socket left by a crashed prior session on this
    # display (best-effort; files we don't own are skipped). Without this,
    # Xvfb aborts with "Could not create lock file in /tmp/.XNN-lock".
    disp_num = _DISPLAY.lstrip(":").split(".")[0]
    for stale in (f"/tmp/.X{disp_num}-lock", f"/tmp/.X11-unix/X{disp_num}"):  # noqa: S108
        try:
            os.unlink(stale)
        except OSError:
            pass

    # xauth requires the auth file to already exist before `add`.
    with open(_XAUTHORITY, "a"):
        pass

    # MIT-MAGIC-COOKIE so only processes holding XAUTHORITY (the same
    # ms-remote unit + the stream unit, which share the file) can attach.
    cookie = secrets.token_hex(16)
    subprocess.run(  # noqa: S603
        ["xauth", "-f", _XAUTHORITY, "add", _DISPLAY, "MIT-MAGIC-COOKIE-1", cookie],  # noqa: S607
        check=False,
    )

    xvfb = subprocess.Popen(  # noqa: S603
        [  # noqa: S607
            "Xvfb",
            _DISPLAY,
            "-screen",
            "0",
            f"{_RESOLUTION}x24",
            "-auth",
            _XAUTHORITY,
            "-nolisten",
            "tcp",
        ]
    )
    if not _wait_for_display(_READY_TIMEOUT_S):
        logger.error("Xvfb on %s never became ready; exiting", _DISPLAY)
        xvfb.terminate()
        sys.exit(1)
    logger.info("Xvfb ready on %s (%s)", _DISPLAY, _RESOLUTION)

    wm = subprocess.Popen([_WM], env=_env())  # noqa: S603
    logger.info("window manager '%s' started", _WM)

    children = [wm, xvfb]

    def _shutdown(*_args: Any) -> None:
        logger.info("remote-x: shutting down session")
        for proc in children:
            if proc.poll() is None:
                proc.terminate()
        for proc in children:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    # Supervise: if Xvfb dies the session is unusable, so exit non-zero and
    # let systemd restart the whole unit (the stream unit is PartOf us and
    # cycles with it). A WM crash is recoverable - just respawn it.
    while True:
        time.sleep(2.0)
        if xvfb.poll() is not None:
            logger.error("Xvfb exited (rc=%s); exiting for restart", xvfb.returncode)
            if wm.poll() is None:
                wm.terminate()
            sys.exit(1)
        if wm.poll() is not None:
            logger.warning("window manager exited (rc=%s); respawning", wm.returncode)
            wm = subprocess.Popen([_WM], env=_env())  # noqa: S603
            children[0] = wm


if __name__ == "__main__":
    main()
