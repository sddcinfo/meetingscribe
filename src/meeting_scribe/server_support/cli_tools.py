"""Locate sibling CLI executables (``sddc``) from inside the daemons.

The net daemon's admin routes (``routes/admin_warp.py``,
``routes/admin_provision.py``) shell out to the ``sddc`` console script
for WARP + PXE-serve lifecycle. The catch: the systemd **user** unit
runs with a deliberately minimal ``PATH`` (``.venv/bin`` + the system
bin dirs), while ``sddc`` is installed into the operator's
mise-managed Python and is reachable on an interactive shell only
because mise/direnv augment ``PATH``. So a bare ``subprocess.run(["sddc",
…])`` from the daemon raises ``FileNotFoundError`` - which is exactly
why "WARP up worked on the CLI but 500'd in the web UI".

``resolve_sddc()`` searches the daemon's ``PATH`` *plus* the standard
operator tool dirs (``~/.local/bin`` and the mise shims dir) so the
binary is found regardless of how stripped the service environment is.
The mise shim is version-independent (``…/mise/shims/sddc`` survives a
Python minor-version bump), so we prefer it over the version-pinned
``…/installs/python/<ver>/bin`` path.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path


def _augmented_path() -> str:
    """Return ``$PATH`` with the operator tool dirs appended.

    Appended (not prepended) so we never shadow system tools like
    ``nmcli``/``iw`` that the daemon resolves from ``/usr/bin`` - we
    only make *additional* names (``sddc``) resolvable.
    """
    home = Path.home()
    extra = [
        home / ".local" / "bin",
        # mise shims - stable across tool-version bumps.
        Path(os.environ.get("XDG_DATA_HOME", home / ".local" / "share")) / "mise" / "shims",
    ]
    current = os.environ.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]
    parts += [str(p) for p in extra if p.is_dir()]
    return os.pathsep.join(parts)


def resolve_sddc() -> str:
    """Return an invocable path to the ``sddc`` CLI.

    Resolution order: the daemon ``PATH``, then the operator tool dirs
    (``~/.local/bin``, mise shims). Falls back to the bare name
    ``"sddc"`` when nothing is found, so the caller's ``subprocess``
    surfaces a clean ``FileNotFoundError`` that the route turns into a
    user-facing error rather than crashing.
    """
    return shutil.which("sddc", path=_augmented_path()) or "sddc"
