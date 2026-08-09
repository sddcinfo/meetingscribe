"""``/api/kiosk/*`` - read-only endpoints the kiosk role consumes.

All routes are guarded by ``require_kiosk_listener`` so they 404 from
the canonical HTTPS listener, plus ``require_role(Role.ADMIN, Role.KIOSK)``
so an admin can call them too for debugging.

Endpoints:
  * ``GET /api/kiosk/settings`` - narrow projection of admin settings
                                       (appliance_pin, hdmi_*, popout_layout,
                                       active_meeting_id only).
  * ``GET /api/kiosk/popout-layout`` - the server-authoritative popout layout
                                       blob (or ``null`` if no laptop admin
                                       has saved one yet).
"""

from __future__ import annotations

import fastapi
from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from meeting_scribe.auth import Role, require_role
from meeting_scribe.auth.guards import require_kiosk_listener
from meeting_scribe.kiosk.hdmi_status import read_status as _read_hdmi_status
from meeting_scribe.runtime import state

router = APIRouter()


def _appliance_pin() -> str:
    """Resolve the 4-digit appliance PIN. Lazy import to avoid early-
    boot circulars during route registration."""
    from meeting_scribe.cli._common import appliance_pin

    return appliance_pin()


def _admin_ssid() -> str:
    """The live admin/guest join SSID (e.g. ``Dell Meeting 9416``). Single
    source of truth in ``wifi``; the kiosk idle splash shows it so a guest can
    join the appliance standalone."""
    from meeting_scribe.wifi import _admin_ssid as _resolve_ssid

    try:
        return _resolve_ssid()
    except Exception:
        return ""


def _default_language_pair() -> list[str]:
    """The configured default meeting language pair (e.g. ``["en", "ja"]``).

    Lets the standalone kiosk seed its cold idle columns from the configured
    profile instead of a hardcoded fallback. Reuses the speakerphone resolver
    (settings meeting_languages, else the default_meeting_profile), which with
    no active meeting yields the profile default.
    """
    from meeting_scribe.speakerphone import api as sp_api

    return sp_api._meeting_languages()


def _kiosk_settings_projection() -> dict:
    """Return only the keys the kiosk role is allowed to read."""
    from meeting_scribe.server_support.settings_store import _load_settings_override

    overrides = _load_settings_override() or {}
    return {
        "appliance_pin": _appliance_pin(),
        "admin_ssid": _admin_ssid(),
        "default_language_pair": _default_language_pair(),
        "hdmi_enabled": bool(overrides.get("hdmi_enabled", True)),
        "hdmi_mode": str(overrides.get("hdmi_mode", "auto")),
        "hdmi_rotation": int(overrides.get("hdmi_rotation", 0)),
        "hdmi_idle_sleep_minutes": int(overrides.get("hdmi_idle_sleep_minutes", 0)),
        "popout_layout": overrides.get("popout_layout"),
        "hdmi_status": _read_hdmi_status(),
        "active_meeting_id": (
            state.current_meeting.meeting_id
            if getattr(state, "current_meeting", None) is not None
            else None
        ),
    }


@router.get(
    "/api/kiosk/settings",
    dependencies=[
        Depends(require_kiosk_listener),
        Depends(require_role(Role.ADMIN, Role.KIOSK)),
    ],
)
async def kiosk_settings(request: fastapi.Request) -> JSONResponse:
    """Narrow projection for the kiosk-runtime + kiosk browser."""
    _ = request  # quiet ruff F841 - fastapi requires the param
    return JSONResponse(_kiosk_settings_projection())


def _kiosk_speakerphone_projection() -> dict:
    """Narrow read-only view the kiosk uses to render the button toast.

    Carries the last button press *with its action outcome* plus enough
    current state to render a truthful confirmation/error message - and
    the privacy_mode flag for the "ephemeral - not saved" badge. No
    control surface is exposed.
    """
    from meeting_scribe.audio.local_sink import should_enable_local_sink
    from meeting_scribe.server_support.settings_store import _effective_privacy_mode
    from meeting_scribe.speakerphone import api as sp_api

    payload = sp_api.build_state_payload()
    interp = payload.get("interpretation", {}) or {}
    meeting = payload.get("meeting", {}) or {}
    enabled = bool(interp.get("enabled", False))
    return {
        "last_press": payload.get("last_press"),
        "interpretation": {
            "enabled": enabled,
            "room_tts_language": str(interp.get("room_tts_language", "all")),
            "mic_muted": bool(interp.get("mic_muted", False)),
        },
        "meeting": {"recording": bool(meeting.get("recording", False))},
        # No configured meeting language pair makes a TTS/direction toggle a
        # no-op cycle; surface it so the kiosk toast can warn instead of a
        # false confirmation.
        "languages_degraded": not (payload.get("meeting_languages") or []),
        # Interpretation is on but no sink will actually engage (no room/admin
        # TTS sink configured): the toast must warn instead of a false "TTS on",
        # so a standalone operator is not left wondering why it is silent.
        "tts_no_sink": enabled and not should_enable_local_sink(),
        "privacy_mode": _effective_privacy_mode(),
    }


@router.get(
    "/api/kiosk/speakerphone-state",
    dependencies=[
        Depends(require_kiosk_listener),
        Depends(require_role(Role.ADMIN, Role.KIOSK)),
    ],
)
async def kiosk_speakerphone_state(request: fastapi.Request) -> JSONResponse:
    """Last button press + outcome + minimal state for the kiosk toast."""
    _ = request
    return JSONResponse(_kiosk_speakerphone_projection())


@router.get(
    "/api/kiosk/popout-layout",
    dependencies=[
        Depends(require_kiosk_listener),
        Depends(require_role(Role.ADMIN, Role.KIOSK)),
    ],
)
async def kiosk_popout_layout(request: fastapi.Request) -> JSONResponse:
    """Return the server-authoritative popout layout or ``null``."""
    _ = request
    from meeting_scribe.server_support.settings_store import _load_settings_override

    overrides = _load_settings_override() or {}
    return JSONResponse(
        {
            "layout": overrides.get("popout_layout"),
            "version": int(overrides.get("popout_layout_version", 0)),
        }
    )
