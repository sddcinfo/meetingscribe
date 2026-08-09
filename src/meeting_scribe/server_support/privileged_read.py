"""Privileged file read: a plain ``open`` that falls back to ``sudo -n cat``.

Several root-owned config files must be READ by the unprivileged operator account
that runs the server: the netplan ``90-NM-*.yaml`` mirrors (``0600 root``) and the
NetworkManager keyfiles under ``/etc/NetworkManager/system-connections`` (``0600
root``). The operator holds NOPASSWD sudo, but a bare ``open`` never consults
sudo, so a direct read is denied and the caller silently no-ops - the stale-AP
netplan scrub and the duplicate-STA-UUID guard both quietly stopped working that
way.

This is the read counterpart of the ipset/leases privilege seam
(``firewall_allowlist._read_leases_text``): try a plain read first (so unit tests
pointing at a temp file stay hermetic), then fall back to ``sudo -n cat`` when the
read is denied. ``-n`` fails fast instead of blocking on a TTY prompt. Returns
``None`` on any failure so every caller stays fail-safe.
"""

from __future__ import annotations

import logging
import subprocess

logger = logging.getLogger(__name__)

_READ_TIMEOUT_S = 5.0


def read_text_privileged(path: str, *, timeout: float = _READ_TIMEOUT_S) -> str | None:
    """Return ``path``'s contents via a plain read, else ``sudo -n cat``; None on failure.

    A missing file returns ``None`` WITHOUT a privileged spawn - only a denied
    read is worth escalating.
    """
    try:
        with open(path) as fh:
            return fh.read()
    except PermissionError:
        pass  # root-only file: fall through to the privileged read.
    except (FileNotFoundError, OSError) as exc:
        logger.debug("privileged read: %s unreadable (%s)", path, exc)
        return None
    try:
        proc = subprocess.run(  # noqa: S603
            ["sudo", "-n", "cat", path],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("privileged read: sudo cat %s failed (%s)", path, exc)
        return None
    if proc.returncode != 0:
        logger.debug("privileged read: sudo cat %s rc=%d", path, proc.returncode)
        return None
    return proc.stdout
