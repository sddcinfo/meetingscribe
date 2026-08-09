"""Appliance identity: does this host carry the Dell appliance posture?

The admin auth model (Service-Tag-derived password, sign-in gate) exists
for the appliance deployment, where strangers join the box's own AP and
the password is printed from the Dell Service Tag. A non-appliance host
(LAN server, dev box) has neither a Dell identity nor untrusted AP
clients, so auth defaults OFF there: the LAN is the trust boundary,
matching the single-operator posture. ``SCRIBE_AUTH_REQUIRED`` overrides
in both directions; unknown hardware fails CLOSED (auth on) so a broken
DMI read can never silently open the appliance.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

_SYS_VENDOR_PATH = Path("/sys/class/dmi/id/sys_vendor")

_ENV_TRUE = frozenset({"1", "true", "yes", "on"})
_ENV_FALSE = frozenset({"0", "false", "no", "off"})


@lru_cache(maxsize=1)
def auth_required() -> bool:
    """Profile-level default for the admin sign-in gate. SCRIBE_AUTH_REQUIRED
    forces it either way; otherwise the host profile decides (gb10 True,
    linux-server/macos False). This is only the DEFAULT: the real per-route
    decision is the tiered auth in admin_guard (privileged routes gate on every
    host regardless of this). Kept here as a thin delegate so existing
    consumers and the .cache_clear() test seam keep working."""
    env = os.environ.get("SCRIBE_AUTH_REQUIRED", "").strip().lower()
    if env in _ENV_TRUE:
        return True
    if env in _ENV_FALSE:
        return False
    from meeting_scribe.host_profile import get_host_profile

    return get_host_profile().auth_required
