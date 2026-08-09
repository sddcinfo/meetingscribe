"""Splatfarm radio-claim flag - the single source of truth for the
splatfarm <-> meeting-scribe radio mutual-exclusivity check.

Deliberately a dependency-free leaf module (stdlib ``os`` only) so it can be
imported from ``preflight`` and the ``net_daemon`` without dragging in the
``wifi`` <-> ``wifi_ap_state`` import cycle. ``wifi_ap_state`` re-exports these
names so existing callers keep working off the same flag path.

The MT7925 is single-radio: meeting-scribe's AP (DellDemo-AP / wlP9s9) and
splatfarm's field-capture AP (splatfarm-field, hostapd) share one wiphy and are
mutually exclusive. ``splatfarm-field-ap.service`` creates this flag while it
owns the radio; meeting-scribe MUST then stand down (no AP bring-up, no captive
:80, and the splat viewer owns :443). The flag is cleared when the field AP stops.
"""

from __future__ import annotations

import os

SPLAT_RADIO_FLAG = "/run/splatfarm/radio-claimed"


def splat_owns_radio() -> bool:
    """True when splatfarm has claimed the shared MT7925 radio (field mode)."""
    try:
        return os.path.exists(SPLAT_RADIO_FLAG)
    except OSError:
        return False
