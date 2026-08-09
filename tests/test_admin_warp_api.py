"""``/api/admin/warp/...`` REST surface.

Validates:

* Admin gating on every endpoint (401/403 when admin guard refuses).
* ``GET /status`` aggregates nmcli + ``wg show`` + Cloudflare trace
  into one composite response.
* ``POST /up`` shells out to ``sddc gb10 warp up`` and surfaces a
  structured 422 when the captive-portal gate refuses, with the
  CLI's stderr passed through verbatim so the UI can render the
  portal URL inline.
* ``POST /down`` shells out to ``sddc gb10 warp down`` and surfaces
  errors as 500 with detail.

The subprocess call is stubbed via ``subprocess.run``; no actual
sddc-cli or nmcli is invoked during the suite.
"""

from __future__ import annotations

import subprocess
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient


def _build_app(*, admin_ok: bool) -> FastAPI:
    from meeting_scribe.routes import admin_warp as admin_warp_mod

    # Pin the sddc resolver to the bare name so the argv assertions below
    # (which match ``["sddc", "gb10", "warp", ...]``) stay stable
    # regardless of where sddc actually resolves on the test runner.
    admin_warp_mod.resolve_sddc = lambda: "sddc"

    if admin_ok:
        admin_warp_mod._require_admin_response = lambda req: None
    else:
        admin_warp_mod._require_admin_response = lambda req: JSONResponse(
            {"error": "admin required"}, status_code=403
        )
    app = FastAPI()
    app.include_router(admin_warp_mod.router)
    return app


def _proc(rc: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


# ─── Admin gating ─────────────────────────────────────────────


def test_all_routes_require_admin() -> None:
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        assert client.get("/api/admin/warp/status").status_code == 403
        assert client.post("/api/admin/warp/up", json={}).status_code == 403
        assert client.post("/api/admin/warp/down").status_code == 403


# ─── GET /status ──────────────────────────────────────────────


def test_status_composes_nm_wg_trace() -> None:
    """Single GET returns ``{nm, wg, trace}`` from three concurrent
    subprocess probes. The UI consumes this composite without
    needing separate round-trips.
    """
    app = _build_app(admin_ok=True)

    def _fake_run(argv, **kwargs):
        # nmcli con show wgcf-profile
        if argv[:2] == ["nmcli", "-t"] and "wgcf-profile" in argv:
            return _proc(
                0,
                stdout=(
                    "GENERAL.STATE:activated\n"
                    "GENERAL.DEVICES:wgcf-profile\n"
                    "connection.autoconnect:no\n"
                ),
            )
        # sudo wg show wgcf-profile
        if argv[:2] == ["sudo", "wg"]:
            return _proc(
                0,
                stdout=(
                    "interface: wgcf-profile\n"
                    "  endpoint: 162.159.192.1:2408\n"
                    "  latest handshake: 47 seconds ago\n"
                    "  transfer: 1.23 KiB received, 5.67 KiB sent\n"
                ),
            )
        # curl trace
        if argv[0] == "curl" and "cdn-cgi/trace" in " ".join(argv):
            return _proc(
                0,
                stdout=("fl=123abc\nip=104.28.1.2\nwarp=on\ncolo=NRT\nloc=JP\n"),
            )
        return _proc(1, stderr="unexpected argv")

    with (
        patch("subprocess.run", side_effect=_fake_run),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/warp/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["nm"]["present"] is True
    assert body["nm"]["active"] is True
    assert body["nm"]["autoconnect"] == "no"
    assert body["wg"]["endpoint"] == "162.159.192.1:2408"
    assert "seconds ago" in body["wg"]["latest_handshake"]
    assert body["trace"]["warp"] == "on"
    assert body["trace"]["colo"] == "NRT"
    assert body["trace"]["ip"] == "104.28.1.2"


def test_status_reports_absent_when_no_nm_connection() -> None:
    """``nmcli con show wgcf-profile`` exits non-zero when the
    connection isn't on disk. That's the clean post-``warp down``
    state (the down command DELETES the NM connection so autoconnect
    can't race) - the UI renders this as "Off - no NM connection
    (clean)" rather than an error.
    """
    app = _build_app(admin_ok=True)

    def _fake_run(argv, **kwargs):
        if "wgcf-profile" in argv and argv[0] == "nmcli":
            return _proc(10, stderr="Error: wgcf-profile - no such connection profile.")
        if argv[:2] == ["sudo", "wg"]:
            return _proc(1, stderr="No such device")
        if argv[0] == "curl":
            return _proc(0, stdout="warp=off\nip=1.2.3.4\ncolo=NRT\n")
        return _proc(1)

    with (
        patch("subprocess.run", side_effect=_fake_run),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/warp/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["nm"]["present"] is False
    assert body["wg"]["endpoint"] is None
    assert body["trace"]["warp"] == "off"


# ─── POST /up ─────────────────────────────────────────────────


def test_up_shells_out_to_sddc_warp_up() -> None:
    """``POST /up`` invokes ``sddc gb10 warp up`` (single source of
    truth for the gate logic) and returns 200 + refreshed nm/wg state
    on success.
    """
    app = _build_app(admin_ok=True)

    calls: list[list[str]] = []

    def _fake_run(argv, **kwargs):
        calls.append(list(argv))
        if argv[:4] == ["sddc", "gb10", "warp", "up"]:
            return _proc(0, stdout="WARP tunnel up (wgcf-profile)\n")
        if argv[0] == "nmcli" and "wgcf-profile" in argv:
            return _proc(0, stdout="GENERAL.STATE:activated\nconnection.autoconnect:no\n")
        if argv[:2] == ["sudo", "wg"]:
            return _proc(0, stdout="  endpoint: 162.159.192.1:2408\n")
        return _proc(1)

    with (
        patch("subprocess.run", side_effect=_fake_run),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/warp/up", json={})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    # The actual gated CLI was called.
    assert any(c[:4] == ["sddc", "gb10", "warp", "up"] for c in calls)


def test_up_route_timeout_covers_cli_readiness_gate() -> None:
    """``sddc gb10 warp up`` now runs a post-up readiness gate that polls egress
    for several seconds before returning. The route must give the CLI well more
    than that budget, or a slow-but-successful bring-up times out mid-flight and
    the UI sees a false failure. Guard against shrinking it below the gate.
    """
    app = _build_app(admin_ok=True)
    seen: dict[str, float | None] = {}

    def _fake_run(argv, **kwargs):
        if argv[:4] == ["sddc", "gb10", "warp", "up"]:
            seen["timeout"] = kwargs.get("timeout")
            return _proc(0, stdout="WARP tunnel up (wgcf-profile)\n")
        if argv[0] == "nmcli" and "wgcf-profile" in argv:
            return _proc(0, stdout="GENERAL.STATE:activated\n")
        if argv[:2] == ["sudo", "wg"]:
            return _proc(0, stdout="  endpoint: 1.2.3.4:2408\n")
        return _proc(1)

    with (
        patch("subprocess.run", side_effect=_fake_run),
        TestClient(app, base_url="http://test") as client,
    ):
        client.post("/api/admin/warp/up", json={})
    # CLI readiness budget is ~8s; the route must allow comfortably beyond that.
    assert seen.get("timeout") is not None and seen["timeout"] >= 30


def test_up_missing_sddc_returns_clean_error_not_500() -> None:
    """Regression: ``sddc`` not on the daemon PATH must NOT crash the
    route with a 500. The 2026-05-29 bug was a bare ``subprocess.run(
    ["sddc", ...])`` raising FileNotFoundError under the stripped
    systemd unit PATH - WARP "worked on the CLI but 500'd in the UI".
    ``_run_argv`` now maps that to rc=127, so the route returns the
    structured 422 refusal with the message, not an ASGI 500.
    """
    app = _build_app(admin_ok=True)

    def _fake_run(argv, **kwargs):
        if argv[:2] == ["sddc", "gb10"]:
            raise FileNotFoundError(2, "No such file or directory", "sddc")
        return _proc(1)

    with (
        patch("subprocess.run", side_effect=_fake_run),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/warp/up", json={})
    assert resp.status_code == 422
    body = resp.json()
    assert body["rc"] == 127
    assert "not found" in body["detail"].lower()


def test_up_passes_through_force_flag() -> None:
    """``{force: true}`` body adds ``--force`` to the CLI invocation."""
    app = _build_app(admin_ok=True)

    captured: list[list[str]] = []

    def _fake_run(argv, **kwargs):
        captured.append(list(argv))
        if argv[:4] == ["sddc", "gb10", "warp", "up"]:
            return _proc(0)
        return _proc(0, stdout="")

    with (
        patch("subprocess.run", side_effect=_fake_run),
        TestClient(app, base_url="http://test") as client,
    ):
        client.post("/api/admin/warp/up", json={"force": True})
    cli_calls = [c for c in captured if c[:4] == ["sddc", "gb10", "warp", "up"]]
    assert cli_calls, "sddc gb10 warp up should have been called"
    assert "--force" in cli_calls[0]


def test_up_returns_422_with_gate_refusal_detail() -> None:
    """When sddc-cli refuses (captive uplink), surface the stderr
    verbatim as 422 so the UI can extract the portal URL.
    """
    app = _build_app(admin_ok=True)

    refusal = (
        "Error: refusing to start WARP - uplink iface 'wlan_sta' reports "
        "connectivity='portal'.\n"
        "  Portal URL: https://hotel.example/login\n"
        "  Finish the hotel / corporate sign-in from a device on the AP, "
        "wait for `meeting-scribe wifi wan status` to show "
        "`connectivity=full`, then re-run `sddc gb10 warp up`.\n"
    )

    def _fake_run(argv, **kwargs):
        if argv[:4] == ["sddc", "gb10", "warp", "up"]:
            return _proc(1, stderr=refusal)
        return _proc(0)

    with (
        patch("subprocess.run", side_effect=_fake_run),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/warp/up", json={})
    assert resp.status_code == 422
    body = resp.json()
    assert body["error"] == "warp_up_refused"
    # The portal URL is in the detail so the UI can extract it.
    assert "https://hotel.example/login" in body["detail"]


# ─── POST /down ───────────────────────────────────────────────


def test_down_shells_out_and_returns_refreshed_nm_state() -> None:
    app = _build_app(admin_ok=True)

    def _fake_run(argv, **kwargs):
        if argv[:4] == ["sddc", "gb10", "warp", "down"]:
            # Successful down - the CLI deletes the NM connection.
            return _proc(0, stdout="WARP tunnel down and NM connection deleted\n")
        if argv[0] == "nmcli" and "wgcf-profile" in argv:
            # Post-down: connection gone.
            return _proc(10, stderr="no such connection")
        return _proc(0)

    with (
        patch("subprocess.run", side_effect=_fake_run),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/warp/down")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["nm"]["present"] is False


def test_down_returns_500_when_cli_fails() -> None:
    app = _build_app(admin_ok=True)

    def _fake_run(argv, **kwargs):
        if argv[:4] == ["sddc", "gb10", "warp", "down"]:
            return _proc(2, stderr="Error: nmcli con delete failed")
        return _proc(0)

    with (
        patch("subprocess.run", side_effect=_fake_run),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/warp/down")
    assert resp.status_code == 500
    body = resp.json()
    assert body["error"] == "warp_down_failed"
    assert "nmcli con delete failed" in body["detail"]


# ─── POST /license ────────────────────────────────────────────


_VALID_KEY = "aBC1d2E3-fGH4i5J6-kLM7n8O9"


def test_license_rejects_bad_format_without_shelling_out() -> None:
    """A pasted blob (or argv/shell smuggling) is rejected on shape BEFORE
    any subprocess runs, and the key is never echoed back."""
    app = _build_app(admin_ok=True)

    calls: list[list[str]] = []

    def _fake_run(argv, **kwargs):
        calls.append(list(argv))
        return _proc(0)

    bad = "not a key; rm -rf /"
    with (
        patch("subprocess.run", side_effect=_fake_run),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/warp/license", json={"license_key": bad})
    assert resp.status_code == 400
    assert resp.json() == {"error": "invalid_license_format"}
    # Never shelled out, never echoed the input.
    assert not any(c[:3] == ["sddc", "gb10", "warp"] for c in calls)


def test_license_applies_and_keeps_tunnel_off() -> None:
    """With WARP off, applying a license leaves it off (off-by-default holds);
    the key is passed as a single argv element."""
    app = _build_app(admin_ok=True)

    calls: list[list[str]] = []

    def _fake_run(argv, **kwargs):
        calls.append(list(argv))
        # nmcli status: connection absent (WARP off).
        if argv[0] == "nmcli" and "wgcf-profile" in argv:
            return _proc(10, stderr="no such connection")
        if argv[:5] == ["sddc", "gb10", "warp", "license", _VALID_KEY]:
            return _proc(0, stdout="WARP+ license applied")
        return _proc(0)

    with (
        patch("subprocess.run", side_effect=_fake_run),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/warp/license", json={"license_key": _VALID_KEY})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "warp_active": False}
    # The key was an argv element, and we never ran `warp up` (off stays off).
    assert any(c == ["sddc", "gb10", "warp", "license", _VALID_KEY] for c in calls)
    assert not any(c[:4] == ["sddc", "gb10", "warp", "up"] for c in calls)


def test_license_redacts_key_in_failure_detail() -> None:
    """On apply failure the key (and its first-8 prefix) is scrubbed from the
    returned detail."""
    app = _build_app(admin_ok=True)

    def _fake_run(argv, **kwargs):
        if argv[0] == "nmcli" and "wgcf-profile" in argv:
            return _proc(10, stderr="no such connection")
        if argv[:4] == ["sddc", "gb10", "warp", "license"]:
            # CLI echoes the first 8 chars of the key on failure.
            return _proc(
                1, stderr=f"Applying WARP+ license {_VALID_KEY[:8]}... failed for {_VALID_KEY}"
            )
        return _proc(0)

    with (
        patch("subprocess.run", side_effect=_fake_run),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/warp/license", json={"license_key": _VALID_KEY})
    assert resp.status_code == 422
    body = resp.json()
    assert body["error"] == "license_apply_failed"
    assert _VALID_KEY not in body["detail"]
    assert _VALID_KEY[:8] not in body["detail"]


def test_license_restarts_tunnel_when_warp_was_on() -> None:
    """With WARP up, a license apply restarts the tunnel (down then up) so the
    new tier takes effect on a fresh handshake."""
    app = _build_app(admin_ok=True)

    calls: list[list[str]] = []

    def _fake_run(argv, **kwargs):
        calls.append(list(argv))
        if argv[0] == "nmcli" and "wgcf-profile" in argv:
            return _proc(0, stdout="GENERAL.STATE:activated\nconnection.autoconnect:no\n")
        return _proc(0)

    with (
        patch("subprocess.run", side_effect=_fake_run),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/warp/license", json={"license_key": _VALID_KEY})
    assert resp.status_code == 200
    assert any(c == ["sddc", "gb10", "warp", "down"] for c in calls)
    assert any(c[:4] == ["sddc", "gb10", "warp", "up"] for c in calls)
