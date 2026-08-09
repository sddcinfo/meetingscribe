"""Admin WAN management API endpoints.

Wires :mod:`meeting_scribe.wifi_wan` into typed admin routes that the
admin-UI WAN tab calls. Every route here is gated by
``_require_admin_response`` (cookie auth) and CSRF-protected by the
Origin allowlist middleware.

Profile resources are addressed by stable uuid4 ``id`` - SSID is
display-only. Full ids are returned unsanitized so the admin UI can
copy/paste them verbatim (per ``feedback_no_id_truncation``).

Endpoints:

* ``GET /api/admin/wan/status`` - per-iface state + active default
* ``GET /api/admin/wan/profiles`` - list (PSK is NEVER returned)
* ``POST /api/admin/wan/profiles`` - add; body ``{ssid, psk_ref, bssid?}``
* ``DELETE /api/admin/wan/profiles/{id}`` - remove by uuid4
* ``POST /api/admin/wan/profiles/{id}/set-active`` - mark active
* ``POST /api/admin/wan/up`` - body ``{id}``; bring up STA
* ``POST /api/admin/wan/down`` - tear down STA
* ``GET /api/admin/wan/scan`` - iw scan results
* ``GET /api/admin/wan/portal-creds`` - ``?id=``; presence only, NEVER plaintext
* ``PUT /api/admin/wan/portal-creds`` - ``{id, username, password, portal_type, portal_origin?}``
* ``DELETE /api/admin/wan/portal-creds`` - ``?id=``; tombstone the stored creds
* ``POST /api/admin/wan/portal-login`` - ``{id}``; trigger captive-portal sign-in
"""

from __future__ import annotations

import logging
import uuid as _uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from meeting_scribe.host_profile import Cap
from meeting_scribe.server_support import secret_store, secrets, settings_store
from meeting_scribe.server_support.admin_guard import _require_admin_response
from meeting_scribe.server_support.capability_gate import (
    capability_degraded,
    capability_unavailable,
)

logger = logging.getLogger(__name__)
router = APIRouter()


def _bad_request(detail: str, *, code: int = 400, **extra) -> JSONResponse:
    payload = {"error": detail}
    payload.update(extra)
    return JSONResponse(payload, status_code=code)


def _public_profile(profile: dict) -> dict:
    """Strip any non-public fields. PSK refs are public; PSK plaintext never is.

    The ``security`` field is resolved via the dual-read normaliser so
    legacy profiles persisted with ``open: bool`` only still report a
    well-defined security type to the UI.
    """
    return {
        "id": profile["id"],
        "ssid": profile["ssid"],
        "bssid": profile.get("bssid"),
        "band": profile.get("band") or "auto",
        "security": settings_store._resolve_wan_profile_security(profile),
        # .get(): legacy pre-Phase-2 profiles may omit the key entirely; a
        # KeyError here would 500 the whole profile list.
        "psk_ref": profile.get("psk_ref"),
        "channel": profile.get("channel"),
        "regdomain": profile.get("regdomain"),
        "last_seen": profile.get("last_seen"),
        "allow_weak_signal": bool(profile.get("allow_weak_signal", False)),
        # Captive-portal sign-in strategy (default cisco_ise). The portal
        # username/password are NEVER returned - only the strategy + the
        # operator-confirmed origin. Presence of stored creds is reported by
        # the dedicated GET /portal-creds endpoint.
        "portal_type": settings_store._resolve_wan_portal_type(profile),
        "portal_origin": profile.get("portal_origin"),
    }


# Phase 2 create-able security types. ``owe`` / ``wpa3-sae`` are
# parse-only (deferred to Phase 5 alongside OWE so the dual-write
# rollback contract holds end-to-end). ``wpa-eap`` stays parse-only
# in v1 - no EAP credential model. ``unknown`` is never a valid
# create input.
_PHASE2_CREATABLE_SECURITY: frozenset[str] = frozenset({"open", "wpa2-psk"})
_PHASE2_DEFERRED_SECURITY: frozenset[str] = frozenset({"owe", "wpa3-sae"})


def _security_requires_psk(security: str) -> bool:
    return security in ("wpa2-psk", "wpa3-sae", "wpa-eap")


# ─── status / scan ─────────────────────────────────────────────


@router.get("/api/admin/wan/status")
async def get_wan_status(request: Request) -> JSONResponse:
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    from meeting_scribe import wifi_wan

    try:
        return JSONResponse(await wifi_wan.wan_status())
    except FileNotFoundError:
        # No nmcli on this host: WAN is unmanaged (wired LAN server), not
        # broken. The card renders the unavailable state instead of erroring.
        return JSONResponse({"available": False, "ifaces": [], "detail": "wan tooling not present"})


@router.get("/api/admin/wan/scan")
async def get_wan_scan(request: Request) -> JSONResponse:
    """Scan upstream WiFi networks (consolidated by SSID + security).

    Adds Phase 4 enrichment: top-level ``ap_channel`` so the UI can
    colour scan rows green (channel-match) vs amber (mismatch - will
    trigger retune) without a separate ``/wan/status`` round-trip. The
    AP channel comes from the kernel via ``wifi.runtime_ap_channel()``,
    which is the same source the retune coordinator consults - so the
    UI's "would retune to ch N" preview matches what would actually
    happen.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    from meeting_scribe import wifi as _wifi
    from meeting_scribe import wifi_wan

    # Non-DFS only: drop DFS 5 GHz / 6 GHz BSSes so the appliance never shows a
    # network it can't associate to on the single radio. This filters BOTH the
    # consolidated rows and the raw per-BSS list.
    degraded = capability_degraded(Cap.NETWORKMANAGER, feature="wifi wan")
    if degraded is not None:
        return degraded
    entries = wifi_wan.drop_dfs(await wifi_wan.scan_upstream())
    groups = wifi_wan.consolidate_scan(entries)
    ap_channel = await _wifi.runtime_ap_channel()
    return JSONResponse(
        {
            # Consolidated form is what the admin UI renders - one row
            # per (SSID, security). ``security`` is the canonical enum
            # - ``open | owe | wpa2-psk | wpa3-sae | wpa-eap | unknown``
            # - the UI shows the type explicitly and disables the
            # "Use" button for create-deferred types in this phase
            # (owe, wpa3-sae, wpa-eap, unknown). ``creatable`` is a
            # server-side hint so the UI doesn't need to duplicate the
            # phase policy.
            "networks": [
                {
                    "ssid": g.ssid,
                    "security": g.security,
                    "creatable": g.security in _PHASE2_CREATABLE_SECURITY,
                    "bands": list(g.bands),
                    "best_signal_dbm": g.best_signal_dbm,
                    "best_signal_band": g.best_signal_band,
                    "ap_count": g.ap_count,
                    "channels": list(g.channels),
                }
                for g in groups
            ],
            # Raw BSSes for the few callers that want BSS-level detail
            # (CLI ``wifi wan scan --raw``, future advanced tooling).
            "entries": [
                {
                    "ssid": e.ssid,
                    "bssid": e.bssid,
                    "channel": e.channel,
                    "signal_dbm": e.signal_dbm,
                    "security": e.security,
                }
                for e in entries
            ],
            # Live AP channel - drives the channel-match colour pill in
            # the UI scan rows. None when the AP is down.
            "ap_channel": ap_channel,
        }
    )


# ─── profiles CRUD ─────────────────────────────────────────────


@router.get("/api/admin/wan/profiles")
async def get_wan_profiles(request: Request) -> JSONResponse:
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    return JSONResponse(
        {
            "profiles": [_public_profile(p) for p in settings_store._load_wan_profiles()],
            "active_id": settings_store._effective_wan_active_profile_id(),
        }
    )


@router.post("/api/admin/wan/profiles")
async def post_wan_profile(request: Request) -> JSONResponse:
    """Create a new WAN profile.

    Body shape (Phase 2 canonical):

      ``{ssid, security, psk_ref?, bssid?, band?, channel?}``

    Legacy compat: ``{ssid, open: true, ...}`` and ``{ssid, psk_ref,
    ...}`` (no security field) still work - the resolver normalises.

    Same-network dedupe: when a profile with the same (ssid, security)
    already exists, it is updated in place (band/bssid/psk) and returned
    with ``200 {"existing": true}`` instead of creating a duplicate
    (``201`` stays the fresh-create response).

    Rejection codes:

      * ``400`` - shape errors (invalid ssid/bssid/band/psk_ref/etc.).
      * ``422 deferred_to_phase_5`` - ``security ∈ {owe, wpa3-sae}``;
        creation is deferred so the dual-write rollback contract
        stays faithful (no profile shape unknown to a Phase-1 binary).
      * ``422 not_supported_v1`` - ``security == "wpa-eap"``; no EAP
        credential model in v1.
      * ``422 psk_resolve_failed`` - ``psk_ref`` not present in the
        age credentials store.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except ValueError, RuntimeError:
        return _bad_request("body must be JSON")
    if not isinstance(body, dict):
        return _bad_request("body must be a JSON object")
    ssid = body.get("ssid")
    psk_ref = body.get("psk_ref")
    # ``psk`` is the actual Wi-Fi passphrase the operator types in the UI.
    # We store it in the encrypted secret store under a generated ref and
    # persist only that ref on the profile (the plaintext is never echoed
    # back or saved in settings.json). ``psk_ref`` stays accepted for the
    # power-user / pre-provisioned-key path.
    psk = body.get("psk")
    bssid = body.get("bssid")
    band = body.get("band") or "auto"
    if not settings_store._is_valid_ssid(ssid):
        return _bad_request("invalid ssid")

    # Resolve security from the body. Accept these shapes:
    # {security: <enum>} - canonical
    # {open: true} - legacy "open" alias
    # {psk: <passphrase>} - wpa2-psk (UI password field)
    # {psk_ref: <REF>} - wpa2-psk (pre-provisioned key)
    explicit_security = body.get("security")
    if explicit_security is not None:
        if not settings_store._is_valid_wan_security(explicit_security):
            return _bad_request(
                f"invalid security; expected one of {sorted(settings_store._VALID_WAN_SECURITY)}"
            )
        security = explicit_security
    elif body.get("open") is True:
        security = "open"
    elif psk or psk_ref:
        security = "wpa2-psk"
    else:
        return _bad_request(
            "security is required (use security={open|wpa2-psk}, or "
            "legacy open=true / psk=<passphrase> / psk_ref=<REF>)"
        )

    # Enforce Phase 2 create-policy. OWE / SAE deferred to Phase 5;
    # EAP not supported in v1; ``unknown`` is never create-able.
    if security in _PHASE2_DEFERRED_SECURITY:
        return _bad_request(
            f"{security} profiles are recognised in scans but cannot be "
            "saved as profiles until the schema-rollback window closes "
            "(next release)",
            code=422,
            error_code="deferred_to_phase_5",
            security=security,
        )
    if security == "wpa-eap":
        return _bad_request(
            "WPA-Enterprise (802.1X) is recognised in scans but cannot "
            "be saved as a profile in v1 (no EAP credential model yet)",
            code=422,
            error_code="not_supported_v1",
            security=security,
        )
    if security == "unknown":
        return _bad_request(
            "cannot create a profile for an unknown security type",
            code=422,
            error_code="unknown_security",
        )

    # Cross-field PSK requirement. For a secured network the operator
    # supplies EITHER a plaintext ``psk`` (the common UI path) OR a
    # pre-provisioned ``psk_ref`` - never both, never neither.
    if _security_requires_psk(security):
        if psk and psk_ref:
            return _bad_request("supply either psk or psk_ref, not both")
        if not psk and not psk_ref:
            return _bad_request(
                f"psk (passphrase) or psk_ref is required for security={security!r}"
            )
    else:
        if psk or psk_ref:
            return _bad_request(f"security={security!r} must not include a psk/psk_ref")

    if bssid is not None and not settings_store._is_valid_bssid(bssid):
        return _bad_request("invalid bssid")
    if not settings_store._is_valid_wan_band(band):
        return _bad_request("invalid band; expected auto|a|bg")

    # Same-network dedupe. Re-submitting an (ssid, security) that is
    # already saved must UPDATE that profile, not mint another uuid4 row:
    # the UI's "Add & Connect" is retried after every failed join, and
    # each retry used to append a duplicate profile for the same network.
    existing = next(
        (
            p
            for p in settings_store._find_wan_profiles_by_ssid(ssid)
            if settings_store._resolve_wan_profile_security(p) == security
        ),
        None,
    )

    # Plaintext passphrase path: validate as a WPA2 passphrase (8-63
    # printable ASCII), store it in the encrypted secret store under a
    # generated ref, and persist only the ref on the profile. On a dedupe
    # update the existing generated ref is overwritten in place (rotating
    # the password), so the secret store doesn't accumulate orphan keys;
    # an operator-provisioned (non ``WAN_PSK_*``) ref is never clobbered.
    if psk:
        if not isinstance(psk, str) or not (8 <= len(psk) <= 63) or any(ord(c) > 126 for c in psk):
            return _bad_request("psk must be a WPA2 passphrase of 8-63 printable ASCII characters")
        existing_ref = existing.get("psk_ref") if existing else None
        if existing_ref and existing_ref.startswith("WAN_PSK_"):
            psk_ref = existing_ref
        else:
            psk_ref = f"WAN_PSK_{_uuid.uuid4().hex.upper()}"
        try:
            secret_store.set_secret(psk_ref, psk)
        except (secret_store.SecretWriteError, ValueError) as exc:
            logger.warning("wan profile create: PSK store failed: %s", exc)
            return _bad_request("could not store the Wi-Fi password", code=500)
    elif psk_ref:
        # Pre-provisioned key path: format-check + confirm it exists in
        # the credentials store (skippable for the setup/import opt-out).
        if not settings_store._is_valid_psk_ref(psk_ref):
            return _bad_request("invalid psk_ref")
        if not body.get("skip_psk_validation") and not secrets.psk_ref_exists(psk_ref):
            return _bad_request(
                "psk_ref not present in credentials store",
                code=422,
                error_code="psk_resolve_failed",
                psk_ref=psk_ref,
            )

    if existing is not None:
        updated = dict(existing)
        updated["band"] = band
        if bssid is not None:
            updated["bssid"] = bssid
        if _security_requires_psk(security):
            updated["psk_ref"] = psk_ref
        settings_store._save_wan_profile(updated)
        return JSONResponse(
            {"profile": _public_profile(updated), "existing": True}, status_code=200
        )

    profile = {
        "id": str(_uuid.uuid4()),
        "ssid": ssid,
        "bssid": bssid,
        "band": band,
        "security": security,
        "psk_ref": psk_ref,  # None for open networks
        "channel": None,
        "regdomain": None,
        "last_seen": None,
    }
    settings_store._save_wan_profile(profile)
    return JSONResponse({"profile": _public_profile(profile)}, status_code=201)


@router.delete("/api/admin/wan/profiles/{profile_id}")
async def delete_wan_profile(profile_id: str, request: Request) -> JSONResponse:
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    if not settings_store._is_valid_uuid4_str(profile_id):
        return _bad_request("invalid profile id")
    if not settings_store._delete_wan_profile(profile_id):
        return _bad_request("no profile with that id", code=404)
    return JSONResponse({"deleted": profile_id})


@router.post("/api/admin/wan/profiles/{profile_id}/set-active")
async def post_wan_profile_set_active(profile_id: str, request: Request) -> JSONResponse:
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    if not settings_store._is_valid_uuid4_str(profile_id):
        return _bad_request("invalid profile id")
    try:
        settings_store._set_wan_active_profile_id(profile_id)
    except ValueError as exc:
        return _bad_request(str(exc), code=404)
    return JSONResponse({"active_id": profile_id})


# ─── up / down ─────────────────────────────────────────────────


@router.post("/api/admin/wan/up")
async def post_wan_up(request: Request) -> JSONResponse:
    """Bring up the WAN association for a saved profile.

    Body: ``{id, retune_ap?: bool = true, force?: bool = true}``.

    Phase 3 added:
      * ``retune_ap`` - when the target SSID's strongest BSS is on a
        different channel than the AP, retune the AP to match.
      * ``force`` - bounce the AP even when guests are connected.
        Defaults to ``true``: the single-radio AP/STA coexistence on
        the MT7925 means a channel mismatch makes the upstream
        unreachable, so a connected guest cannot be allowed to block
        the retune. Pass ``force=false`` only from a UI surface that
        has already prompted the operator.

    Error codes:
      * 404 ``no_profile`` - id not in settings.
      * 409 ``guests_connected`` - retune would drop connected
        clients; only emitted when caller explicitly passes
        ``force=false``. Body includes ``clients``, ``target_channel``,
        ``current_channel`` so the UI can render a confirm dialog.
      * 409 ``uplink_dfs_only`` - the network is reachable only on a DFS
        radar channel, which the appliance can't use on its single radio.
        Body includes ``target_channel`` / ``current_channel`` when known.
      * 422 ``ssid_not_visible`` - no compatible BSS in the latest
        scan; body includes ``scanned`` count.
      * 422 ``bss_drift`` - supplicant associated to a
        different BSS than the preflight chose; body includes
        ``expected_*`` / ``actual_*``.
      * 422 ``psk_resolve_failed`` - psk_ref not present in the age
        credentials store.
      * 500 ``wan_up_failed`` - anything else (NM error).
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    unavailable = capability_unavailable(Cap.NETWORKMANAGER, feature="wifi wan")
    if unavailable is not None:
        return unavailable
    try:
        body = await request.json()
    except ValueError, RuntimeError:
        return _bad_request("body must be JSON")
    if not isinstance(body, dict):
        return _bad_request("body must be a JSON object")
    profile_id = body.get("id")
    if not settings_store._is_valid_uuid4_str(profile_id):
        return _bad_request("invalid id")
    retune_ap = body.get("retune_ap", True)
    if not isinstance(retune_ap, bool):
        return _bad_request("retune_ap must be a bool")
    force = body.get("force", True)
    if not isinstance(force, bool):
        return _bad_request("force must be a bool")
    allow_weak_signal = body.get("allow_weak_signal", False)
    if not isinstance(allow_weak_signal, bool):
        return _bad_request("allow_weak_signal must be a bool")

    from meeting_scribe import wifi_wan

    try:
        result = await wifi_wan.wan_up(
            profile_id,
            retune_ap=retune_ap,
            force_retune=force,
            allow_weak_signal=allow_weak_signal,
        )
    except wifi_wan.WanUpError as exc:
        if exc.code == "uplink_not_co_channel":
            # Auto-connect is co-channel-only; moving the AP needs retune_ap=True.
            return _bad_request(
                "uplink_not_co_channel",
                code=409,
                error_code="uplink_not_co_channel",
                **exc.detail,
            )
        if exc.code == "uplink_too_weak":
            return _bad_request(
                "uplink_too_weak",
                code=422,
                error_code="uplink_too_weak",
                **exc.detail,
            )
        if exc.code == "uplink_dfs_only":
            # The network is only reachable on a DFS radar channel. On the
            # single radio the AP would have to follow the STA there and black
            # out for a CAC window, so DFS is unsupported: leave the AP up and
            # report a clear reason.
            return _bad_request(
                "This network is only on a DFS (radar) channel, which the "
                "appliance can't use. Pick a 2.4 GHz or non-DFS 5 GHz network.",
                code=409,
                error_code="uplink_dfs_only",
                **exc.detail,
            )
        if exc.code == "guests_connected":
            return _bad_request(
                "guests_connected",
                code=409,
                error_code="guests_connected",
                **exc.detail,
            )
        if exc.code == "ssid_not_visible":
            return _bad_request(
                "ssid_not_visible",
                code=422,
                error_code="ssid_not_visible",
                **exc.detail,
            )
        if exc.code == "bss_drift":
            return _bad_request(
                "bss_drift",
                code=422,
                error_code="bss_drift",
                **exc.detail,
            )
        return _bad_request(f"wan_up_error: {exc.code}", code=500)
    except (secrets.SecretNotFoundError, secrets.SecretDecryptError) as exc:
        logger.warning("wan_up: PSK resolve failed for %s: %s", profile_id, exc)
        return _bad_request("psk_resolve_failed", code=422)
    except ValueError as exc:
        return _bad_request(str(exc), code=404)
    except RuntimeError as exc:
        logger.warning("wan_up failed for %s: %s", profile_id, exc)
        return _bad_request("wan_up_failed", code=500)

    retune = result.get("retune")
    return JSONResponse(
        {
            "active_id": profile_id,
            "associated_bss": result.get("associated_bss"),
            "retune": (
                {
                    "applied": retune.applied,
                    "skipped": retune.skipped,
                    "reason": retune.reason,
                    "clients": retune.clients,
                    "target_channel": retune.target_channel,
                    "target_band": retune.target_band,
                    "current_channel": retune.current_channel,
                }
                if retune is not None
                else None
            ),
        }
    )


@router.post("/api/admin/wan/down")
async def post_wan_down(request: Request) -> JSONResponse:
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    unavailable = capability_unavailable(Cap.NETWORKMANAGER, feature="wifi wan")
    if unavailable is not None:
        return unavailable
    from meeting_scribe import wifi_wan

    await wifi_wan.wan_down()
    return JSONResponse({"ok": True})


@router.post("/api/admin/wan/prefer-sta")
async def post_wan_prefer_sta(request: Request) -> JSONResponse:
    """Set the "prefer Wi-Fi (STA) over wired LAN" posture.

    Body: ``{"enable": bool}``. When enabled, the STA default route gets
    a metric below the wired LAN so Wi-Fi wins whenever both are up -
    for when the wired port is a defunct/secondary network (e.g. the
    GB10↔GB10 crossover with no internet). Applied AP-safely (route
    metric + ``device reapply``, never a wan_up/AP retune).
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    unavailable = capability_unavailable(Cap.NETWORKMANAGER, feature="wifi wan")
    if unavailable is not None:
        return unavailable
    try:
        body = await request.json()
    except ValueError, RuntimeError:
        body = {}
    if not isinstance(body, dict) or "enable" not in body:
        return _bad_request('body must be {"enable": bool}')
    enable = bool(body["enable"])

    from meeting_scribe import wifi_wan

    try:
        result = await wifi_wan.apply_prefer_sta(enable)
    except Exception as exc:
        logger.exception("apply_prefer_sta failed")
        return JSONResponse(
            {"error": "prefer_sta_failed", "detail": str(exc)[:400]}, status_code=500
        )
    return JSONResponse({"ok": True, **result})


# ─── captive-portal credentials + sign-in ──────────────────────
#
# Credentials are write-only from the UI's perspective: they are stored in the
# encrypted secret store and NEVER returned by any GET. All routes are keyed by
# profile uuid4 so the right portal strategy is selected even when two profiles
# share an SSID.

_PORTAL_CRED_MAX_LEN = 512


def _profile_or_400(profile_id: object) -> tuple[dict | None, JSONResponse | None]:
    """Resolve a profile by uuid4 ``id`` or return an error response."""
    if not settings_store._is_valid_uuid4_str(profile_id):
        return None, _bad_request("invalid id")
    profile = settings_store._find_wan_profile_by_id(profile_id)  # type: ignore[arg-type]
    if profile is None:
        return None, _bad_request("no profile with that id", code=404)
    return profile, None


@router.get("/api/admin/wan/portal-creds")
async def get_wan_portal_creds(request: Request) -> JSONResponse:
    """Report whether portal creds are stored for a profile. Presence ONLY."""
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    profile, err = _profile_or_400(request.query_params.get("id"))
    if err is not None:
        return err
    assert profile is not None
    from meeting_scribe import wifi_wan

    ukey, pkey = wifi_wan.portal_credential_keys(profile["ssid"])
    user_set = secret_store.has_secret(ukey)
    pass_set = secret_store.has_secret(pkey)
    return JSONResponse(
        {
            "id": profile["id"],
            "ssid": profile["ssid"],
            "stored": user_set and pass_set,
            "username_set": user_set,
            "password_set": pass_set,
            "portal_type": settings_store._resolve_wan_portal_type(profile),
            "portal_origin": profile.get("portal_origin"),
        }
    )


@router.put("/api/admin/wan/portal-creds")
async def put_wan_portal_creds(request: Request) -> JSONResponse:
    """Store portal credentials + the sign-in strategy for a profile.

    Body: ``{id, username, password, portal_type, portal_origin?}``. The
    secret values are written to the encrypted store and never echoed back.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except ValueError, RuntimeError:
        return _bad_request("body must be JSON")
    if not isinstance(body, dict):
        return _bad_request("body must be a JSON object")
    profile, err = _profile_or_400(body.get("id"))
    if err is not None:
        return err
    assert profile is not None

    username = body.get("username")
    password = body.get("password")
    for label, val in (("username", username), ("password", password)):
        if not isinstance(val, str) or not val or len(val) > _PORTAL_CRED_MAX_LEN:
            return _bad_request(f"{label} must be a non-empty string (<= {_PORTAL_CRED_MAX_LEN})")

    portal_type = body.get("portal_type") or "cisco_ise"
    if not settings_store._is_valid_portal_type(portal_type):
        return _bad_request(
            f"invalid portal_type; expected one of {sorted(settings_store._VALID_PORTAL_TYPE)}"
        )
    portal_origin = body.get("portal_origin")
    if portal_origin is not None and not settings_store._is_valid_portal_origin(portal_origin):
        return _bad_request("invalid portal_origin (host only, no scheme/path)")

    from meeting_scribe import wifi_wan

    ukey, pkey = wifi_wan.portal_credential_keys(profile["ssid"])
    try:
        secret_store.set_secrets({ukey: username, pkey: password})
    except (secret_store.SecretWriteError, ValueError) as exc:
        logger.warning("portal-creds write failed for %s: %s", profile["id"], exc)
        return _bad_request("could not store credentials", code=500)

    # Persist the strategy on the profile (the dict copy carries the new keys).
    updated = dict(profile)
    updated["portal_type"] = portal_type
    if portal_origin is not None:
        updated["portal_origin"] = portal_origin
    settings_store._save_wan_profile(updated)

    return JSONResponse(
        {
            "id": profile["id"],
            "stored": True,
            "username_set": True,
            "password_set": True,
            "portal_type": portal_type,
            "portal_origin": updated.get("portal_origin"),
        }
    )


@router.delete("/api/admin/wan/portal-creds")
async def delete_wan_portal_creds(request: Request) -> JSONResponse:
    """Delete stored portal creds for a profile (tombstones the local store)."""
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    profile, err = _profile_or_400(request.query_params.get("id"))
    if err is not None:
        return err
    assert profile is not None
    from meeting_scribe import wifi_wan

    ukey, pkey = wifi_wan.portal_credential_keys(profile["ssid"])
    try:
        ur = secret_store.delete_secret(ukey)
        pr = secret_store.delete_secret(pkey)
    except secret_store.SecretWriteError as exc:
        logger.warning("portal-creds delete failed for %s: %s", profile["id"], exc)
        return _bad_request("could not delete credentials", code=500)
    return JSONResponse(
        {
            "id": profile["id"],
            "deleted_local": ur["deleted_local"] or pr["deleted_local"],
            "legacy_suppressed": ur["legacy_suppressed"] or pr["legacy_suppressed"],
        }
    )


@router.post("/api/admin/wan/portal-login")
async def post_wan_portal_login(request: Request) -> JSONResponse:
    """Trigger captive-portal sign-in for a profile using its stored strategy."""
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    unavailable = capability_unavailable(Cap.NETWORKMANAGER, feature="wifi wan")
    if unavailable is not None:
        return unavailable
    try:
        body = await request.json()
    except ValueError, RuntimeError:
        return _bad_request("body must be JSON")
    if not isinstance(body, dict):
        return _bad_request("body must be a JSON object")
    profile, err = _profile_or_400(body.get("id"))
    if err is not None:
        return err
    assert profile is not None
    from meeting_scribe import wifi_wan

    ok, message = await wifi_wan.portal_login(
        profile["ssid"],
        portal_type=settings_store._resolve_wan_portal_type(profile),
        portal_origin=profile.get("portal_origin"),
    )
    return JSONResponse({"ok": ok, "message": message}, status_code=200 if ok else 422)
