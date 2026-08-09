"""WAN (upstream WiFi / gateway) profile persistence.

Extracted from ``settings_store.py`` for the size ceiling. Re-exported at
the bottom of ``settings_store.py`` so ``from settings_store import X``
keeps working for every symbol defined here.

v1 schema. See docs/plans/wifi-wan-gateway.md for the full rationale.
Storage is split across these top-level keys in ``settings.json``:

  wan_active_profile_id uuid4 str | None
  wan_wired_profile_name str | None (NM connection name we claimed on enP7s7)
  wan_wired_metric_original int | None (prior route-metric so a future restore is possible)
  wan_profiles list[WanProfile]
  wan_captive_state { wlan_sta: { connectivity, portal_url, probed_at } }

A WanProfile is a dict:
  { id: uuid4-str, ssid: str, bssid: str|None, psk_ref: str, regdomain: str|None,
    last_seen: iso8601|None }
"""

from __future__ import annotations

import re

from meeting_scribe.server_support.settings_store import (
    _is_valid_regdomain,
    _load_settings_override,
    _save_settings_override,
)

SETTINGS_WAN_ACTIVE_PROFILE_ID = "wan_active_profile_id"
SETTINGS_WAN_WIRED_PROFILE_NAME = "wan_wired_profile_name"
SETTINGS_WAN_WIRED_METRIC_ORIGINAL = "wan_wired_metric_original"
SETTINGS_WAN_PROFILES = "wan_profiles"
SETTINGS_WAN_CAPTIVE_STATE = "wan_captive_state"
SETTINGS_WAN_PREFER_STA = "wan_prefer_sta"

# Matches RFC 4122 lowercase canonical uuid4 form (the form ``uuid.uuid4()``
# emits via ``str()``). Profile ids are user-visible and must never be
# truncated in display (per feedback_no_id_truncation).
_UUID4_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")

# colon-separated 6-octet hex MAC (e.g. AA:BB:CC:DD:EE:FF). Upper- or lower-case.
_BSSID_RE = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")

# psk_ref keys in the age store are SCREAMING_SNAKE_CASE (e.g.
# UPSTREAM_WIFI_PSK, PORTAL_USERNAME, PORTAL_PASSWORD).
_PSK_REF_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")

# NM ``wifi.band`` values; ``auto`` is our internal sentinel meaning
# "omit the property so the supplicant picks across both bands".
_VALID_WAN_BANDS: frozenset[str] = frozenset({"auto", "a", "bg"})

# Canonical security enum carried by WAN profiles. See
# :mod:`meeting_scribe.wifi_sta.Security` for the operational mapping
# to nmcli ``wifi-sec.key-mgmt``. The validator accepts the full set
# (including ``wpa-eap``/``unknown``) so profiles persisted by future
# binaries can be read back; the REST/CLI create paths restrict the
# subset that is actually create-able in v1.
_VALID_WAN_SECURITY: frozenset[str] = frozenset(
    {"open", "owe", "wpa2-psk", "wpa3-sae", "wpa-eap", "unknown"}
)

# Captive-portal sign-in strategy for an upstream profile. ``cisco_ise``
# is the proven Central-Web-Auth flow (DellEfficiency_Guest); ``generic_form``
# is a same-origin-locked best-effort form post; ``manual`` stores credentials
# but never auto-submits (operator signs in via the portal page).
_VALID_PORTAL_TYPE: frozenset[str] = frozenset({"cisco_ise", "generic_form", "manual"})
_DEFAULT_PORTAL_TYPE = "cisco_ise"

# Host (no scheme/path) that ``generic_form`` is allowed to POST credentials
# to - operator-confirmed at save time and enforced at sign-in. Hostnames /
# IPv4 / bracketless IPv6; length-bounded.
_PORTAL_ORIGIN_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,255}$")

# IEEE 802.11 SSID - 1..32 octets. We additionally require valid UTF-8
# str (which Python str already is) and disallow embedded NULs.
_SSID_MAX_OCTETS = 32

# 2.4 GHz (1-14) and 5 GHz (32-177) channel range - defensive bounds
# for the optional ``channel`` field on a WAN profile, used by the
# channel-coexistence preflight in Phase 3 as a "last-seen" hint.
_VALID_WAN_CHANNEL_RANGE = range(1, 178)


def _is_valid_uuid4_str(value: object) -> bool:
    return isinstance(value, str) and bool(_UUID4_RE.match(value))


def _is_valid_psk_ref(value: object) -> bool:
    return isinstance(value, str) and bool(_PSK_REF_RE.match(value))


def _is_valid_bssid(value: object) -> bool:
    return isinstance(value, str) and bool(_BSSID_RE.match(value))


def _is_valid_wan_band(value: object) -> bool:
    return isinstance(value, str) and value in _VALID_WAN_BANDS


def _is_valid_wan_security(value: object) -> bool:
    return isinstance(value, str) and value in _VALID_WAN_SECURITY


def _is_valid_portal_type(value: object) -> bool:
    return isinstance(value, str) and value in _VALID_PORTAL_TYPE


def _is_valid_portal_origin(value: object) -> bool:
    return isinstance(value, str) and bool(_PORTAL_ORIGIN_RE.match(value))


def _resolve_wan_portal_type(profile: dict) -> str:
    """Portal sign-in strategy for a profile; defaults to ``cisco_ise``."""
    pt = profile.get("portal_type")
    return pt if pt in _VALID_PORTAL_TYPE else _DEFAULT_PORTAL_TYPE


def _is_valid_wan_channel(value: object) -> bool:
    return (
        isinstance(value, int) and not isinstance(value, bool) and value in _VALID_WAN_CHANNEL_RANGE
    )


def _is_valid_ssid(value: object) -> bool:
    if not isinstance(value, str):
        return False
    if "\x00" in value:
        return False
    octets = value.encode("utf-8")
    return 1 <= len(octets) <= _SSID_MAX_OCTETS


def _is_valid_wan_profile(value: object) -> bool:
    """Return True iff ``value`` is a well-formed WanProfile dict.

    **Dual-shape acceptance (Phase 2 dual-read window).** The validator
    accepts BOTH the legacy shape (``{open: bool, psk_ref: str|None}``)
    AND the canonical Phase-2+ shape
    (``{security: Security, psk_ref: str|None, channel: int|None, ...}``).
    The reader normalises in :func:`_resolve_wan_profile_security`;
    callers consume the resolved enum.

    ``psk_ref`` is optional for the OPEN / OWE security types; required
    for WPA-PSK / SAE / EAP at the CLI/REST boundary (this validator
    only checks shape correctness, not the cross-field requirement).
    """
    if not isinstance(value, dict):
        return False
    if not _is_valid_uuid4_str(value.get("id")):
        return False
    if not _is_valid_ssid(value.get("ssid")):
        return False
    psk_ref = value.get("psk_ref")
    if psk_ref is not None and not _is_valid_psk_ref(psk_ref):
        return False
    bssid = value.get("bssid")
    if bssid is not None and not _is_valid_bssid(bssid):
        return False
    band = value.get("band")
    # Older profiles may omit ``band`` entirely; treat that as auto.
    if band is not None and not _is_valid_wan_band(band):
        return False
    # ``security`` is the new canonical field; ``open`` is the legacy
    # bool. Either may be present (dual-write emits both); both being
    # absent is also OK (very old profiles - interpreted as "wpa2-psk
    # if psk_ref else unknown" by the resolver).
    security = value.get("security")
    if security is not None and not _is_valid_wan_security(security):
        return False
    legacy_open = value.get("open")
    if legacy_open is not None and not isinstance(legacy_open, bool):
        return False
    channel = value.get("channel")
    if channel is not None and not _is_valid_wan_channel(channel):
        return False
    regdomain = value.get("regdomain")
    if regdomain is not None and not (
        isinstance(regdomain, str) and _is_valid_regdomain(regdomain)
    ):
        return False
    portal_type = value.get("portal_type")
    if portal_type is not None and not _is_valid_portal_type(portal_type):
        return False
    portal_origin = value.get("portal_origin")
    if portal_origin is not None and not _is_valid_portal_origin(portal_origin):
        return False
    # Sticky weak-signal opt-in (operator forced a below-floor uplink once;
    # the reconciler's re-up honors it from then on).
    allow_weak = value.get("allow_weak_signal")
    if allow_weak is not None and not isinstance(allow_weak, bool):
        return False
    last_seen = value.get("last_seen")
    return not (last_seen is not None and not isinstance(last_seen, str))


def _resolve_wan_profile_security(profile: dict) -> str:
    """Normalise a profile's security field across the dual-write window.

    Mirrors ``meeting_scribe.wifi_wan._profile_security`` (kept here in
    settings-store land so the schema layer can answer "what security
    does this profile represent?" without importing wifi_wan).

    Returns one of: ``"open" | "owe" | "wpa2-psk" | "wpa3-sae" |
    "wpa-eap" | "unknown"``.
    """
    sec = profile.get("security")
    if sec in _VALID_WAN_SECURITY:
        return sec
    if profile.get("open") is True:
        return "open"
    if profile.get("psk_ref"):
        return "wpa2-psk"
    # No ``security``, no ``open: True``, no ``psk_ref`` - treat as
    # plain open (the pre-Phase-2 convention where absence of psk_ref
    # implicitly meant "open"). Matches wifi_wan._profile_security.
    return "open"


def _project_legacy_open_field(security: str) -> bool:
    """Map the canonical security enum to the legacy ``open: bool`` field.

    Dual-write helper - every save emits this so a rolled-back
    pre-Phase-2 binary reads the profile in the shape it expects.
    """
    return security == "open"


def _effective_wan_active_profile_id() -> str | None:
    override = _load_settings_override().get(SETTINGS_WAN_ACTIVE_PROFILE_ID)
    if override is None:
        return None
    if _is_valid_uuid4_str(override):
        return override  # type: ignore[return-value]
    return None


def _effective_wan_prefer_sta() -> bool:
    """True when the WiFi STA uplink should be preferred over the wired LAN.

    Travel-router posture: the wired port may go to a defunct/secondary
    network, so the STA default route is given a metric below wired's.
    Defaults to False (wired-preferred - the appliance's normal posture).
    """
    return bool(_load_settings_override().get(SETTINGS_WAN_PREFER_STA, False))


def _set_wan_prefer_sta(value: bool) -> None:
    """Persist the prefer-STA-uplink posture."""
    _save_settings_override({SETTINGS_WAN_PREFER_STA: bool(value)})


def _load_wan_profiles() -> list[dict]:
    """Return the persisted list of WAN profiles. Filters out malformed entries.

    Returns a shallow-copied list so callers can mutate safely without
    touching the cache.
    """
    raw = _load_settings_override().get(SETTINGS_WAN_PROFILES)
    if not isinstance(raw, list):
        return []
    return [dict(p) for p in raw if _is_valid_wan_profile(p)]


def _find_wan_profile_by_id(profile_id: str) -> dict | None:
    for prof in _load_wan_profiles():
        if prof.get("id") == profile_id:
            return prof
    return None


def _find_wan_profiles_by_ssid(ssid: str) -> list[dict]:
    """All profiles matching ``ssid``. Used for disambiguation in the CLI."""
    return [p for p in _load_wan_profiles() if p.get("ssid") == ssid]


def _save_wan_profile(profile: dict) -> None:
    """Insert or update a WAN profile (keyed by ``id``).

    Raises ``ValueError`` if the profile fails validation - settings
    must never contain a malformed profile (the validators are the
    contract enforced at every write).

    **Dual-write (Phase 2 → Phase 5 rollback window).** Every save
    normalises to BOTH:

      * ``security: Security`` (the new canonical field)
      * ``open: bool`` (derived: True iff security == "open";
                                False otherwise - preserves legacy
                                read path for a pre-Phase-2 binary)

    The dual-write closes in Phase 5 when ``open`` is dropped from the
    schema. Until then, rolling back any commit between Phase 2 and
    Phase 5 leaves an older binary reading the legacy field correctly.

    OWE / wpa3-sae profile *creation* is rejected at the REST/CLI
    boundary in Phase 2 (Codex iter-3/4 advisory: their legacy
    projection would be ambiguous to an older binary). Phase 5 lifts
    that restriction. Until then, every shape this writer produces has
    a faithful legacy interpretation.
    """
    if not _is_valid_wan_profile(profile):
        raise ValueError(f"malformed wan profile: {profile!r}")
    normalised = dict(profile)
    security = _resolve_wan_profile_security(normalised)
    normalised["security"] = security
    normalised["open"] = _project_legacy_open_field(security)
    profiles = _load_wan_profiles()
    profile_id = normalised["id"]
    profiles = [p for p in profiles if p.get("id") != profile_id]
    profiles.append(normalised)
    _save_settings_override({SETTINGS_WAN_PROFILES: profiles})


def _delete_wan_profile(profile_id: str) -> bool:
    """Remove a WAN profile by id. Returns True iff something was deleted."""
    profiles = _load_wan_profiles()
    remaining = [p for p in profiles if p.get("id") != profile_id]
    if len(remaining) == len(profiles):
        return False
    _save_settings_override({SETTINGS_WAN_PROFILES: remaining})
    return True


def _set_wan_active_profile_id(profile_id: str | None) -> None:
    """Persist (or clear) the active WAN profile id.

    Validates that ``profile_id`` either refers to an existing profile
    or is ``None``. Refuses to set a non-existent id.
    """
    if profile_id is None:
        _save_settings_override({SETTINGS_WAN_ACTIVE_PROFILE_ID: None})
        return
    if not _is_valid_uuid4_str(profile_id):
        raise ValueError(f"not a uuid4: {profile_id!r}")
    if _find_wan_profile_by_id(profile_id) is None:
        raise ValueError(f"no wan profile with id {profile_id!r}")
    _save_settings_override({SETTINGS_WAN_ACTIVE_PROFILE_ID: profile_id})


def _load_wan_wired_state() -> tuple[str | None, int | None]:
    """Return ``(connection_name, prior_metric)`` for the claimed wired profile.

    Either component may be ``None`` if we have never claimed the wired
    profile (the WAN feature has never been used) or the previous metric
    was unknown.
    """
    over = _load_settings_override()
    name = over.get(SETTINGS_WAN_WIRED_PROFILE_NAME)
    metric = over.get(SETTINGS_WAN_WIRED_METRIC_ORIGINAL)
    if not isinstance(name, str):
        name = None
    if not isinstance(metric, int):
        metric = None
    return name, metric


def _save_wan_wired_state(name: str, original_metric: int | None) -> None:
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"wired profile name must be a non-empty str: {name!r}")
    if original_metric is not None and not isinstance(original_metric, int):
        raise ValueError(f"original_metric must be int or None: {original_metric!r}")
    _save_settings_override(
        {
            SETTINGS_WAN_WIRED_PROFILE_NAME: name,
            SETTINGS_WAN_WIRED_METRIC_ORIGINAL: original_metric,
        }
    )


def _load_wan_captive_state() -> dict:
    """Return the cached per-interface captive-portal probe results."""
    raw = _load_settings_override().get(SETTINGS_WAN_CAPTIVE_STATE)
    if not isinstance(raw, dict):
        return {}
    # Only return entries that look sane - defensive against hand-edits.
    out: dict[str, dict] = {}
    for iface, entry in raw.items():
        if not isinstance(iface, str) or not isinstance(entry, dict):
            continue
        connectivity = entry.get("connectivity")
        portal_url = entry.get("portal_url")
        probed_at = entry.get("probed_at")
        out[iface] = {
            "connectivity": connectivity if isinstance(connectivity, str) else "unknown",
            "portal_url": portal_url if isinstance(portal_url, str) else None,
            "probed_at": probed_at if isinstance(probed_at, str) else None,
        }
    return out


def _save_wan_captive_state(
    iface: str, *, connectivity: str, portal_url: str | None, probed_at: str
) -> None:
    """Update the captive-state cache for one interface."""
    current = _load_wan_captive_state()
    current[iface] = {
        "connectivity": connectivity,
        "portal_url": portal_url,
        "probed_at": probed_at,
    }
    _save_settings_override({SETTINGS_WAN_CAPTIVE_STATE: current})
