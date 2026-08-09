"""WAN STA-profile stamps + live-profile read + drift classification.

Extracted from wifi_wan.py to keep it under the size ceiling. Everything
this module needs from wifi_wan (the ``_run`` seam, timeouts, and the
monkeypatched ``_wan._STAMPS_PATH_OVERRIDE`` test seam) is reached live through
``_wan`` so test patches on ``meeting_scribe.wifi_wan.<name>`` still
intercept; wifi_wan.py re-exports these helpers at its bottom.
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import Literal

import meeting_scribe.wifi_wan as _wan

logger = logging.getLogger("meeting_scribe.wifi_wan")


def _stamps_path() -> Path:
    """Sidecar JSON for psk-ref / psk-hash stamps, keyed by NM con-name.

    Honours ``$XDG_STATE_HOME``; defaults to ``~/.local/state/meeting-scribe``.
    Override the module attribute :data:`_wan._STAMPS_PATH_OVERRIDE` for tests.
    """
    if _wan._STAMPS_PATH_OVERRIDE is not None:
        return _wan._STAMPS_PATH_OVERRIDE
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "meeting-scribe" / "wan-stamps.json"


def _load_stamps() -> dict[str, dict[str, str]]:
    """Parse the sidecar JSON. Missing/malformed file → empty dict."""
    import json

    p = _stamps_path()
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError, PermissionError:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError, ValueError:
        logger.warning("wan-stamps.json is malformed; treating as empty")
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for name, entry in data.items():
        if isinstance(name, str) and isinstance(entry, dict):
            out[name] = {
                "psk_ref": str(entry.get("psk_ref") or ""),
                "psk_hash": str(entry.get("psk_hash") or ""),
            }
    return out


def _save_stamps(stamps: dict[str, dict[str, str]]) -> None:
    """Atomic write - temp file + rename so a crash never truncates."""
    import json

    p = _stamps_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(stamps, sort_keys=True, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _read_stamp(name: str) -> dict[str, str]:
    """Return ``{"psk_ref": ..., "psk_hash": ...}`` for ``name``; empties if missing."""
    return _load_stamps().get(name, {"psk_ref": "", "psk_hash": ""})


def _write_stamp(name: str, psk_ref: str | None, psk_hash_value: str) -> None:
    """Idempotent: stamps overwrite the whole namespace for ``name``."""
    stamps = _load_stamps()
    stamps[name] = {"psk_ref": psk_ref or "", "psk_hash": psk_hash_value or ""}
    _save_stamps(stamps)


def _delete_stamp(name: str) -> None:
    """Drop the stamp for ``name``; no-op if absent."""
    stamps = _load_stamps()
    if name in stamps:
        del stamps[name]
        _save_stamps(stamps)


def _psk_hash(psk: str | None, profile_id: str) -> str:
    """Salted-truncated sha256 of ``psk + profile_id`` (or ``""`` for None).

    Empty input → empty digest. The 16-char prefix is plenty of entropy
    for "did this exact byte string change?" while keeping the stamp
    field compact.
    """
    if not psk:
        return ""
    return hashlib.sha256(f"{psk}{profile_id}".encode()).hexdigest()[:16]


# Drift classes returned by ``_profile_drift``. ``security_class`` and
# ``psk_rotation`` both force ``delete + add`` - the former because
# nmcli refuses to modify between security key-mgmts cleanly (see the
# AP-side equivalent at ``wifi.py:1816-1840``); the latter because the
# only reliable way to swap the PSK secret is to remove the connection
# and re-import. ``benign`` does an in-place modify that NEVER touches
# ``wifi-sec.*``, so it can never reintroduce a WEP code path.
ProfileDrift = Literal["none", "benign", "security_class", "psk_rotation"]


# Fields read by ``_read_live_profile``. ``--show-secrets`` is omitted
# (we never want plaintext PSKs in memory/logs/fixtures); the
# psk-ref / psk-hash stamps live in a sidecar JSON file, not NM's
# stripped-on-Ubuntu ``connection.user-data`` dictionary.
_LIVE_PROFILE_FIELDS = (
    "802-11-wireless-security.key-mgmt,"
    "802-11-wireless.ssid,"
    "802-11-wireless.bssid,"
    "802-11-wireless.band"
)


async def _read_live_profile(name: str) -> dict[str, str] | None:
    """Read the live nmcli profile or ``None`` if the connection doesn't exist.

    Merges the sidecar stamps (psk-ref / psk-hash) into the same return
    shape the diff machinery expects.
    """
    proc = await _wan._run(
        ["nmcli", "-t", "-f", _LIVE_PROFILE_FIELDS, "con", "show", name],
        timeout=_wan._NMCLI_TIMEOUT_SHORT,
    )
    if proc.returncode != 0:
        return None
    out: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        # ``nmcli -t`` backslash-escapes ':' (and '\') inside values -
        # BSSIDs always, SSIDs when they contain a colon. Unescape, or the
        # comparison in _profile_drift never sees equality and every
        # wan_up (incl. the reconciler's 30s re-up) takes the benign-modify
        # path instead of the documented no-op fast path.
        out[key.strip()] = _unescape_nmcli_value(value.strip())
    stamp = _read_stamp(name)
    return {
        "key_mgmt": out.get("802-11-wireless-security.key-mgmt", ""),
        "ssid": out.get("802-11-wireless.ssid", ""),
        # nmcli reports BSSIDs uppercase; desired pins are lowercase.
        "bssid": out.get("802-11-wireless.bssid", "").lower(),
        "band": out.get("802-11-wireless.band", ""),
        "psk_ref_stamp": stamp["psk_ref"],
        "psk_hash_stamp": stamp["psk_hash"],
    }


def _unescape_nmcli_value(value: str) -> str:
    """Undo ``nmcli -t`` value escaping (backslash before ':' or '\\')."""
    out: list[str] = []
    i = 0
    while i < len(value):
        if value[i] == "\\" and i + 1 < len(value):
            out.append(value[i + 1])
            i += 2
            continue
        out.append(value[i])
        i += 1
    return "".join(out)


def _profile_drift(
    live: dict[str, str],
    *,
    desired_key_mgmt: str,
    desired_psk_ref: str | None,
    desired_psk_hash: str,
    desired_ssid: str,
    desired_bssid: str | None,
    desired_band: str,
) -> ProfileDrift:
    """Classify the difference between live nmcli state and desired state.

    Order matters - checks short-circuit on the first match. ``benign``
    is the in-place modify path (never touches ``wifi-sec.*``);
    ``security_class`` and ``psk_rotation`` both force delete+add.
    """
    live_psk_ref = live.get("psk_ref_stamp") or ""
    desired_psk_ref_norm = desired_psk_ref or ""

    # 1. security_class - key-mgmt mismatch OR psk_ref name change.
    if live.get("key_mgmt", "") != desired_key_mgmt:
        return "security_class"
    if live_psk_ref != desired_psk_ref_norm:
        # Covers: both present but different names, present↔absent.
        # The plaintext is irrelevant - the operator pointed the profile
        # at a different ref, so we recreate.
        return "security_class"

    # 2. psk_rotation - same ref name, but hash differs. Triggered by:
    # (a) age-store secret rotated under a stable name,
    # (b) live profile predates the stamping (legacy / missing hash).
    if live.get("psk_hash_stamp", "") != desired_psk_hash:
        return "psk_rotation"

    # 3. benign - SSID / BSSID / band differ; security identity matches.
    if live.get("ssid", "") != desired_ssid:
        return "benign"
    if (live.get("bssid", "") or None) != desired_bssid:
        return "benign"
    if (live.get("band", "") or "auto") != (desired_band or "auto"):
        return "benign"

    return "none"
