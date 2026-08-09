"""Route-level host-capability gating.

Two-stage per the review: a capability is PERMITTED by the profile (static
policy) and separately READY at use time (the binary is not just installed but
its service/socket/device is live). A gate call site checks readiness AFTER the
admin deny-check (never before, or it would leak host posture to an
unauthenticated client) and returns:

  read/status routes  -> capability_degraded()   HTTP 200 {available:false,...}
  mutating routes     -> capability_unavailable() HTTP 503 {available:false,...}

200-degraded is for GET discovery only, so the frontend cards' existing
available:false branch keeps working and route_inventory_baseline stays stable.
A rejected MUTATION must never read as success, so it gets 503 (host lacks the
capability) or 501 (never available on this profile). Callers pass caps as
Cap.* constants; a typo is an AttributeError, not a silent open gate.
"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi.responses import JSONResponse

from meeting_scribe.host_profile import Cap, get_host_profile


def permitted_by_profile(cap: str) -> bool:
    """Static policy: does the selected profile allow this capability at all?"""
    return get_host_profile().has(cap)


def _live(cap: str) -> bool:
    """Cheap, subprocess-free liveness for a permitted capability: proof the
    service/socket/device is actually present, not merely that the binary is
    installed. The route handlers keep their own FileNotFoundError backstops;
    this only decides the response code fast."""
    if cap == Cap.BLUEZ:
        adapters = Path("/sys/class/bluetooth")
        return adapters.is_dir() and any(adapters.iterdir())
    if cap == Cap.PIPEWIRE:
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        return bool(runtime) and Path(runtime, "pipewire-0").exists()
    if cap == Cap.NETWORKMANAGER:
        return Path("/run/NetworkManager").exists()
    return True  # presence-only caps (nvidia-smi, sddc, container stats)


def ready(cap: str) -> tuple[bool, str]:
    """(ok, reason). ok only when permitted AND live."""
    if not permitted_by_profile(cap):
        return False, f"{cap} not available on the {get_host_profile().name} profile"
    if not _live(cap):
        return False, f"{cap} is installed but not running/reachable on this host"
    return True, ""


def _missing(caps: tuple[str, ...]) -> tuple[list[str], list[str]]:
    missing, reasons = [], []
    for cap in caps:
        ok, reason = ready(cap)
        if not ok:
            missing.append(cap)
            reasons.append(reason)
    return missing, reasons


def _payload(missing: list[str], reasons: list[str], feature: str) -> dict:
    prof = get_host_profile().name
    label = feature or ", ".join(missing)
    return {
        "available": False,
        "degraded": True,
        "reason": f"{label} not available on this host ({'; '.join(reasons)})",
        "missing": missing,
        "profile": prof,
    }


def capability_degraded(*caps: str, feature: str = "") -> JSONResponse | None:
    """READ/status routes: 200 degraded when any cap is not ready, else None."""
    missing, reasons = _missing(caps)
    if not missing:
        return None
    return JSONResponse(_payload(missing, reasons, feature), status_code=200)


def capability_unavailable(*caps: str, feature: str = "") -> JSONResponse | None:
    """MUTATING routes: 503 when any cap is not ready, else None. A rejected
    state-change never returns 200. Use status_code 501 explicitly at the call
    site instead when the capability can never exist on this profile."""
    missing, reasons = _missing(caps)
    if not missing:
        return None
    return JSONResponse(_payload(missing, reasons, feature), status_code=503)
