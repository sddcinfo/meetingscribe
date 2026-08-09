"""Admin GB10-provisioning management API endpoints.

Surfaces the ``sddc gb10 serve`` PXE-reimaging server on the net-daemon
admin shell at ``https://10.42.0.1:4443/``. Every route is gated by
``_require_admin_response`` (cookie auth) and CSRF-protected by the
Origin allowlist middleware.

Architectural separation (mirrors :mod:`admin_warp`):

  * The **provisioning logic** (artifact staging, isolation preflight,
    Helm install) lives in ``sddc-cli/src/sddc/commands/gb10_serve.py``.
    That's where the operator-CLI also lives, so the policy is the
    single source of truth.
  * THESE endpoints shell out to the ``sddc`` console script
    (``sddc gb10 serve …``) rather than re-implementing anything. The
    shell-out is the only place meeting-scribe crosses into sddc-cli.

The console-script path is resolved ONCE at module import via
``shutil.which("sddc")`` (falling back to ``/usr/local/bin/sddc``) so a
missing CLI fails the route loudly with a 500 instead of silently per
request. ``python -m sddc`` is intentionally NOT used - there is no
``sddc/__main__.py``.

Provisioning traffic is plain HTTP over the isolated ``10.88.0.0/24``
provisioning LAN. The provision-api answers on ``10.88.0.1:8080``
and nginx serves the manifest at ``http://10.88.0.1/manifest.yaml``.

This router is registered in the net-daemon admin app ONLY
(``net_daemon/admin_app.py``) - provisioning is intentionally
net-daemon-only and is NOT wired into the main app at ``:443``.

Endpoints (all under ``/api/admin/provision/``):

* ``GET /status`` - ``sddc gb10 serve status --json`` (parsed)
* ``POST /up`` - ``sddc gb10 serve up [...]``, streamed stdout
* ``POST /down`` - ``sddc gb10 serve down``, streamed stdout
* ``POST /build-images`` - ``sddc gb10 serve build-images``, streamed
* ``GET /clients`` - proxy ``http://10.88.0.1:8080/clients``
* ``GET /manifest`` - proxy ``http://10.88.0.1/manifest.yaml`` (→ JSON)
* ``GET /events`` - SSE: dnsmasq logs + provision-api heartbeats
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from meeting_scribe.server_support.admin_guard import _require_admin_response
from meeting_scribe.server_support.cli_tools import resolve_sddc

logger = logging.getLogger(__name__)
router = APIRouter()


# Resolve the console-script path once at import. ``resolve_sddc()``
# augments the lookup PATH with the operator tool dirs (~/.local/bin,
# mise shims) so this works under the stripped systemd unit PATH - a
# bare ``shutil.which("sddc")`` returns None there and the old
# ``/usr/local/bin/sddc`` fallback doesn't exist, which would 500 every
# provision route the first time it's exercised.
SDDC_BIN = resolve_sddc()

# provision-api on the isolated LAN. Short timeouts - the admin UI
# polls these and must stay responsive even when the LAN is empty.
_PROVISION_API_CLIENTS_URL = "http://10.88.0.1:8080/clients"
_PROVISION_MANIFEST_URL = "http://10.88.0.1/manifest.yaml"
_PROXY_TIMEOUT = 4.0

# k3s namespace + dnsmasq selector for the live events stream.
_PROVISION_NAMESPACE = "gb10-provision"
_DNSMASQ_SELECTOR = "app.kubernetes.io/component=dnsmasq"

# Heartbeat cadence on the SSE stream so a stalled `kubectl logs -f`
# (no DHCP traffic) doesn't leave the client wondering if it's alive.
_SSE_HEARTBEAT_S = 15.0
_CLI_TIMEOUT = 20.0


# ─── status ────────────────────────────────────────────────────


@router.get("/api/admin/provision/status")
async def get_provision_status(request: Request) -> JSONResponse:
    """Provisioning-server state via ``sddc gb10 serve status --json``.

    Returns the CLI's parsed JSON verbatim. The CLI owns the schema
    (``{up, lan_iface, staged_artifacts, last_up_at, helm_release_status}``);
    this endpoint is a thin authenticated proxy so the JSON contract
    stays single-source-of-truth in sddc-cli.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    proc = await asyncio.to_thread(
        subprocess.run,
        [SDDC_BIN, "gb10", "serve", "status", "--json"],
        capture_output=True,
        text=True,
        timeout=_CLI_TIMEOUT,
        check=False,
    )
    if proc.returncode != 0:
        stderr = (proc.stderr or proc.stdout or "").strip()
        logger.warning("sddc gb10 serve status failed rc=%d: %s", proc.returncode, stderr[:200])
        return JSONResponse(
            {"error": "provision_status_failed", "rc": proc.returncode, "detail": stderr[:400]},
            status_code=500,
        )
    try:
        return JSONResponse(json.loads(proc.stdout))
    except (ValueError, json.JSONDecodeError) as exc:
        logger.warning("sddc gb10 serve status returned non-JSON: %s", exc)
        return JSONResponse(
            {"error": "provision_status_unparseable", "detail": (proc.stdout or "")[:400]},
            status_code=500,
        )


# ─── streamed lifecycle (up / down / build-images) ─────────────


def _stream_cli(argv: list[str]) -> StreamingResponse:
    """Run a long ``sddc`` subcommand, stream its stdout line-by-line.

    The subprocess merges stderr into stdout so the operator sees the
    full transcript (CLI progress + errors) in order. A trailing
    sentinel line reports the exit code so the JS card can render a
    final success/failure state without a separate status round-trip.
    """

    async def _generate():
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            assert proc.stdout is not None
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                yield raw.decode("utf-8", "replace")
            rc = await proc.wait()
        except asyncio.CancelledError:
            # Client disconnected mid-stream. Don't leave the CLI
            # orphaned - terminate it so a half-run `serve up` doesn't
            # keep staging 9 GB in the background.
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=10.0)
                except TimeoutError:
                    proc.kill()
            raise
        # Sentinel: machine-parseable final line for the JS card.
        yield f"\n__SDDC_EXIT__ {rc}\n"

    # text/plain (not SSE) - the JS card reads it as a streamed
    # transcript and watches for the __SDDC_EXIT__ sentinel.
    return StreamingResponse(_generate(), media_type="text/plain")


@router.post("/api/admin/provision/up")
async def post_provision_up(request: Request):
    """Start the provisioning server: ``sddc gb10 serve up [...]``.

    Body (optional): ``{base_iso?: str, skip_staging?: bool}``. The
    isolation preflight + artifact staging + Helm install all happen
    inside the CLI; this endpoint streams the CLI's stdout so the
    operator watches progress live. The "Up" button merely starts the
    server - a fresh GB10 only gets reimaged once it's physically
    plugged into the LAN and powered on (DHCP→PXE).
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

    argv = [SDDC_BIN, "gb10", "serve", "up"]
    base_iso = body.get("base_iso")
    if base_iso:
        if not isinstance(base_iso, str):
            return JSONResponse({"error": "base_iso must be a string"}, status_code=400)
        argv += ["--base-iso", base_iso]
    if body.get("skip_staging") is True:
        argv.append("--skip-staging")
    return _stream_cli(argv)


@router.post("/api/admin/provision/down")
async def post_provision_down(request: Request):
    """Tear the provisioning server down: ``sddc gb10 serve down``.

    Streamed transcript. The destructive-confirmation (clients mid-
    install) is handled client-side in the card - by the time this
    endpoint runs, the operator has already confirmed.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    return _stream_cli([SDDC_BIN, "gb10", "serve", "down"])


@router.post("/api/admin/provision/build-images")
async def post_provision_build_images(request: Request):
    """Build + import the custom container images: ``sddc gb10 serve
    build-images``. Streamed transcript (the build is multi-minute).
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    return _stream_cli([SDDC_BIN, "gb10", "serve", "build-images"])


# ─── proxied reads (clients / manifest) ────────────────────────


@router.get("/api/admin/provision/clients")
async def get_provision_clients(request: Request) -> JSONResponse:
    """Per-MAC provisioning state, proxied from the provision-api.

    Returns ``{clients: [...]}`` from ``http://10.88.0.1:8080/clients``.
    Degrades gracefully to ``{clients: []}`` when the provision-api is
    unreachable (server down, no LAN) so the card renders an empty list
    rather than an error.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    import httpx

    try:
        async with httpx.AsyncClient(timeout=_PROXY_TIMEOUT) as client:
            resp = await client.get(_PROVISION_API_CLIENTS_URL)
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug("provision clients proxy unreachable: %s", exc)
        return JSONResponse({"clients": []})
    # The provision-api may return either a bare list or {clients: [...]}.
    if isinstance(payload, list):
        return JSONResponse({"clients": payload})
    if isinstance(payload, dict):
        payload.setdefault("clients", [])
        return JSONResponse(payload)
    return JSONResponse({"clients": []})


@router.get("/api/admin/provision/manifest")
async def get_provision_manifest(request: Request) -> JSONResponse:
    """The centralized provisioning manifest, proxied + JSON-ified.

    Fetches ``http://10.88.0.1/manifest.yaml`` (nginx static alias),
    parses the YAML, and returns it as a JSON object so the UI can
    display ``target_python`` / ``wheels`` / ``iso`` / ``lan`` without
    a YAML parser in the browser. Returns 503 when unreachable (the
    manifest only exists after a successful ``serve up``).
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    import httpx
    import yaml

    try:
        async with httpx.AsyncClient(timeout=_PROXY_TIMEOUT) as client:
            resp = await client.get(_PROVISION_MANIFEST_URL)
        resp.raise_for_status()
        doc = yaml.safe_load(resp.text)
    except httpx.HTTPError as exc:
        logger.debug("provision manifest proxy unreachable: %s", exc)
        return JSONResponse(
            {"error": "manifest_unreachable", "detail": str(exc)[:200]},
            status_code=503,
        )
    except yaml.YAMLError as exc:
        return JSONResponse(
            {"error": "manifest_unparseable", "detail": str(exc)[:200]},
            status_code=502,
        )
    if not isinstance(doc, dict):
        return JSONResponse({"error": "manifest_not_a_mapping"}, status_code=502)
    return JSONResponse(doc)


# ─── live events (SSE) ─────────────────────────────────────────


@router.get("/api/admin/provision/events")
async def get_provision_events(request: Request):
    """Server-Sent-Events stream of live provisioning activity.

    Multiplexes dnsmasq DHCP/TFTP log lines (``kubectl logs -f`` against
    the ``gb10-provision`` namespace) with periodic heartbeats so a
    quiet wire still keeps the connection visibly alive.

    Robustness: if ``kubectl`` exits (release not deployed, RBAC, etc.)
    the stream emits a single ``event: error`` frame then falls back to
    heartbeat-only so the client isn't left hanging. Client disconnects
    terminate the ``kubectl`` subprocess.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny

    argv = [
        "kubectl",
        "logs",
        "-n",
        _PROVISION_NAMESPACE,
        "-l",
        _DNSMASQ_SELECTOR,
        "-f",
        "--tail",
        "50",
    ]

    async def _events():
        # SSE preamble: tell the browser to retry slowly on drop.
        yield "retry: 5000\n\n"
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except (OSError, ValueError) as exc:
            yield f"event: error\ndata: kubectl unavailable: {exc}\n\n"
            proc = None

        try:
            while True:
                if proc is None or proc.stdout is None:
                    # No log source - heartbeat-only so the client knows
                    # the endpoint is alive but the release isn't logging.
                    await asyncio.sleep(_SSE_HEARTBEAT_S)
                    yield ": heartbeat\n\n"
                    continue
                try:
                    raw = await asyncio.wait_for(proc.stdout.readline(), timeout=_SSE_HEARTBEAT_S)
                except TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                if not raw:
                    # kubectl exited (release gone / RBAC). Report once,
                    # then degrade to heartbeat-only.
                    rc = await proc.wait()
                    yield f"event: error\ndata: log stream ended (kubectl rc={rc})\n\n"
                    proc = None
                    continue
                line = raw.decode("utf-8", "replace").rstrip("\n")
                # Escape embedded newlines per the SSE data-field grammar.
                yield f"data: {line}\n\n"
        except asyncio.CancelledError:
            # Client disconnected - reap kubectl.
            if proc is not None and proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except TimeoutError:
                    proc.kill()
            raise

    return StreamingResponse(
        _events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
