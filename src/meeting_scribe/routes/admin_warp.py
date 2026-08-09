"""Admin WARP management API endpoints.

Wires the WARP (Cloudflare wgcf) tunnel into the admin-UI WAN card.
Every route is gated by ``_require_admin_response`` (cookie auth) and
CSRF-protected by the Origin allowlist middleware.

Architectural separation:

  * The **gate logic** (refuse-to-start-over-a-captive-uplink) lives
    in ``sddc-cli/src/sddc/commands/warp.py``. That's where the
    operator-CLI also lives, so the policy is single-source-of-truth.
  * THESE endpoints shell out to ``sddc gb10 warp …`` rather than
    re-implementing the gate. The shell-out is the only place
    meeting-scribe crosses into sddc-cli - kept minimal and
    structured (parse JSON output, surface error codes verbatim).

Endpoints:

* ``GET /api/admin/warp/status`` - NM connection state + wgcf
  trace info (warp on/off, edge colo, IP).
* ``POST /api/admin/warp/up`` - bring the tunnel up via the
  gated CLI path; surface 422 with structured gate-refusal detail.
* ``POST /api/admin/warp/down`` - tear the tunnel down AND
  delete the NM connection (so autoconnect drift can't auto-up
  the next boot).
"""

from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from meeting_scribe.server_support.admin_guard import _require_admin_response
from meeting_scribe.server_support.cli_tools import resolve_sddc

logger = logging.getLogger(__name__)
router = APIRouter()


_WGCF_NM_CON_NAME = "wgcf-profile"
_CLI_TIMEOUT = 30.0


async def _run_argv(argv: list[str], timeout: float = _CLI_TIMEOUT) -> dict:
    """Run an external command, return ``{rc, stdout, stderr}``.

    Never raises on a missing executable: a ``FileNotFoundError`` (the
    binary isn't on the service ``PATH``) is mapped to ``rc=127`` with a
    descriptive ``stderr`` so the route returns a clean error to the UI
    instead of a 500. This is the exact failure that made WARP "work on
    the CLI but 500 in the web UI" - ``sddc`` resolvable for the
    operator's shell but not the stripped systemd unit.
    """
    try:
        proc = await asyncio.to_thread(
            subprocess.run,
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        return {"rc": 127, "stdout": "", "stderr": f"executable not found: {argv[0]!r} ({exc})"}
    return {"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}


async def _nmcli_status() -> dict:
    """Read NM-side state for the wgcf-profile connection.

    Returns ``{present, active, autoconnect, devices}``. ``active``
    means the connection is currently activated (NM ``GENERAL.STATE
    activated``); ``devices`` is the iface name when present.

    Fail-open: any nmcli error → ``{present: False, ...}``.
    """
    proc = await _run_argv(
        [
            "nmcli",
            "-t",
            "-f",
            "GENERAL.STATE,GENERAL.DEVICES,connection.autoconnect",
            "con",
            "show",
            _WGCF_NM_CON_NAME,
        ],
        timeout=5.0,
    )
    if proc["rc"] != 0:
        return {"present": False, "active": False, "autoconnect": None, "devices": None}
    state: str | None = None
    devices: str | None = None
    autoconnect: str | None = None
    for line in proc["stdout"].splitlines():
        if line.startswith("GENERAL.STATE:"):
            state = line.split(":", 1)[1].strip()
        elif line.startswith("GENERAL.DEVICES:"):
            v = line.split(":", 1)[1].strip()
            devices = v if v and v != "--" else None
        elif line.startswith("connection.autoconnect:"):
            autoconnect = line.split(":", 1)[1].strip()
    return {
        "present": True,
        "active": state == "activated",
        "autoconnect": autoconnect,
        "devices": devices,
    }


async def _wg_show() -> dict:
    """Read WireGuard runtime state for the wgcf interface.

    Returns ``{endpoint, latest_handshake, transfer}`` or all-None
    when the connection is not active.
    """
    proc = await _run_argv(["sudo", "wg", "show", _WGCF_NM_CON_NAME], timeout=5.0)
    if proc["rc"] != 0:
        return {"endpoint": None, "latest_handshake": None, "transfer": None}

    def _grab(pattern: str) -> str | None:
        m = re.search(pattern, proc["stdout"])
        return m.group(1).strip() if m else None

    return {
        "endpoint": _grab(r"endpoint:\s*(\S+)"),
        "latest_handshake": _grab(r"latest handshake:\s*(.+)"),
        "transfer": _grab(r"transfer:\s*(.+)"),
    }


# Short cache for the trace: it is a ~5s network round-trip and the WAN card
# polls status on a timer, so re-hitting Cloudflare on every poll was the bulk
# of the warp/status latency. The trace value changes only when WARP flips
# on/off, which the operator drives, so a few seconds of staleness is fine. The
# trace stays in the DEFAULT status response (the card relies on trace.warp to
# tell "WARP on" from "active but egress not via WARP"); we just cache it.
_TRACE_TTL_S = 4.0
_trace_cache: dict[str, tuple[float, dict]] = {}


async def _trace() -> dict:
    """Cloudflare ``/cdn-cgi/trace`` parse (cached ~4s).

    Used for the "is WARP actually active?" UI badge. Bound to the
    default-route iface (whatever it is) - if WARP is up, the trace
    returns ``warp=on`` and the edge colo. Otherwise reports the
    direct-uplink view.

    Fail-open: any curl error → all-None (and not cached, so the next
    poll retries immediately).
    """
    hit = _trace_cache.get("v")
    if hit is not None and hit[0] > time.monotonic():
        return hit[1]
    proc = await _run_argv(
        ["curl", "-sS", "-m", "5", "https://www.cloudflare.com/cdn-cgi/trace"],
        timeout=8.0,
    )
    if proc["rc"] != 0 or not proc["stdout"]:
        return {"warp": None, "ip": None, "colo": None, "loc": None}
    fields: dict[str, str] = {}
    for line in proc["stdout"].splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            fields[k] = v
    result = {
        "warp": fields.get("warp"),
        "ip": fields.get("ip"),
        "colo": fields.get("colo"),
        "loc": fields.get("loc"),
    }
    _trace_cache["v"] = (time.monotonic() + _TRACE_TTL_S, result)
    return result


@router.get("/api/admin/warp/status")
async def get_warp_status(request: Request) -> JSONResponse:
    """Composite WARP status: NM + WireGuard + trace.

    Returned shape:

      {
        "nm": {present, active, autoconnect, devices},
        "wg": {endpoint, latest_handshake, transfer},
        "trace": {warp, ip, colo, loc},
      }

    The UI uses ``nm.active`` to render the on/off pill, ``trace.warp``
    to confirm traffic is actually routed through Cloudflare, and
    ``wg.latest_handshake`` to surface "last successful handshake N
    seconds ago" as a freshness signal.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    nm, wg, trace = await asyncio.gather(_nmcli_status(), _wg_show(), _trace())
    return JSONResponse({"nm": nm, "wg": wg, "trace": trace})


@router.post("/api/admin/warp/up")
async def post_warp_up(request: Request) -> JSONResponse:
    """Bring WARP up via the gated ``sddc gb10 warp up`` CLI path.

    The captive-portal gate stays in sddc-cli (single source of
    truth - see ``sddc/commands/warp.py::_assert_uplink_safe_for_warp``).
    This endpoint shells out, surfaces ``rc != 0`` with the CLI's
    stderr as a structured 422 so the UI can render the portal URL
    inline when the gate refuses.

    Body (optional): ``{force?: bool = false}`` - passed through as
    ``--force`` to the CLI. Used only when the operator knows the
    probe is mis-classifying (transparent proxy that breaks the NM
    check URL).
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except ValueError, RuntimeError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    force = bool(body.get("force", False))

    argv = [resolve_sddc(), "gb10", "warp", "up"]
    if force:
        argv.append("--force")
    proc = await _run_argv(argv, timeout=45.0)
    if proc["rc"] == 0:
        # Re-read NM/wg state so the UI can update without polling.
        nm = await _nmcli_status()
        wg = await _wg_show()
        return JSONResponse({"ok": True, "nm": nm, "wg": wg})

    # CLI refused. The gate-refusal message includes the portal URL
    # when known; pass it through verbatim so the UI banner has
    # everything it needs.
    stderr = (proc["stderr"] or proc["stdout"] or "").strip()
    return JSONResponse(
        {
            "error": "warp_up_refused",
            "rc": proc["rc"],
            "detail": stderr[:800],
        },
        status_code=422,
    )


@router.post("/api/admin/warp/down")
async def post_warp_down(request: Request) -> JSONResponse:
    """Tear WARP down via ``sddc gb10 warp down``.

    The default sddc-cli ``warp down`` deletes the NM connection
    entirely so autoconnect drift can't auto-up at next boot. That
    behavior is what the UI wants too - explicit Off means "this
    box is not on WARP, full stop". No body parameters.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    proc = await _run_argv([resolve_sddc(), "gb10", "warp", "down"], timeout=15.0)
    if proc["rc"] != 0:
        stderr = (proc["stderr"] or proc["stdout"] or "").strip()
        logger.warning("sddc gb10 warp down failed rc=%d: %s", proc["rc"], stderr[:200])
        return JSONResponse(
            {"error": "warp_down_failed", "rc": proc["rc"], "detail": stderr[:400]},
            status_code=500,
        )
    # Belt-and-suspenders: run the shared enumerate-and-flush teardown so
    # the :4443 button leaves IDENTICAL clean state to the boot path - no
    # leftover tunnel link/route/rule that could keep hijacking the LAN
    # return path. Idempotent; ``sddc warp down`` already did the bulk.
    from meeting_scribe import wifi_wan

    teardown = await wifi_wan.ensure_warp_down()
    nm = await _nmcli_status()
    return JSONResponse({"ok": True, "nm": nm, "teardown": teardown})


# WARP+ license keys look like three dash-joined alphanumeric groups
# (e.g. aBC1d2E3-fGH4i5J6-kLM7n8O9). Validate the shape before shelling out so a
# pasted blob (or an attempt at argv/shell smuggling) never reaches the CLI; the
# key is also secret, so this never echoes it back.
_LICENSE_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def _redact(text: str, secret: str) -> str:
    """Scrub a secret (and its first-8 prefix, which the CLI prints) from text."""
    if not text:
        return text
    out = text.replace(secret, "***")
    if len(secret) >= 8:
        out = out.replace(secret[:8], "***")
    return out


@router.post("/api/admin/warp/license")
async def post_warp_license(request: Request) -> JSONResponse:
    """Apply a WARP+ license key, preserving the current tunnel state.

    Free-tier WARP is the default; this upgrades to WARP+ by pasting a license.
    The key is applied account-side via ``sddc gb10 warp license`` (a wgcf
    update), which does NOT bring the tunnel up. So:

      * If WARP is OFF, the license is applied and the tunnel STAYS off (never
        claims the default route/DNS on a captive uplink, off-by-default holds).
      * If WARP is ON, the tunnel is restarted through the gated path so the new
        tier takes effect on a fresh handshake; a failed restart leaves it down
        and reports the (redacted) detail.

    The license is secret: it is validated for shape, passed as a single argv
    element (never a shell string), and redacted from every response and log.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except ValueError, RuntimeError:
        body = {}
    key = (body.get("license_key") if isinstance(body, dict) else None) or ""
    key = key.strip()
    if not _LICENSE_RE.match(key):
        # Never echo the key; just say the shape is wrong.
        return JSONResponse({"error": "invalid_license_format"}, status_code=400)

    was_active = (await _nmcli_status())["active"]

    apply = await _run_argv([resolve_sddc(), "gb10", "warp", "license", key], timeout=45.0)
    if apply["rc"] != 0:
        detail = _redact((apply["stderr"] or apply["stdout"] or "").strip(), key)
        return JSONResponse(
            {"error": "license_apply_failed", "rc": apply["rc"], "detail": detail[:400]},
            status_code=422,
        )

    # If WARP was up, restart it through the gated CLI so the upgraded tier
    # takes effect on a new handshake. A restart failure (e.g. the captive gate
    # now refuses) leaves it down; report it but do not 500 the whole apply.
    if was_active:
        await _run_argv([resolve_sddc(), "gb10", "warp", "down"], timeout=15.0)
        up = await _run_argv([resolve_sddc(), "gb10", "warp", "up"], timeout=45.0)
        if up["rc"] != 0:
            detail = _redact((up["stderr"] or up["stdout"] or "").strip(), key)
            nm = await _nmcli_status()
            return JSONResponse(
                {
                    "error": "license_applied_restart_failed",
                    "detail": detail[:400],
                    "warp_active": nm["active"],
                },
                status_code=422,
            )

    nm = await _nmcli_status()
    return JSONResponse({"ok": True, "warp_active": nm["active"]})
