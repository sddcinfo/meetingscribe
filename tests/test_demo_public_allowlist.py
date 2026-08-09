"""``_DEMO_PUBLIC_PATHS`` - anonymous demo allowlist in hotspot_guard.

The interactive voice-clone demo at /demo/voice-clone/ is intentionally
public on the captive AP so anyone connected to the hotspot can try it
without first signing in. The page itself plus its single backing POST
(``/api/demo/voice-clone``) MUST bypass the cookie gate.

The original plan to reuse ``_EDITORIAL_PUBLIC_PATHS`` was caught in
code review - that set is an exact-match list of GET page paths, and
``hotspot_guard``'s ``/api/*`` 401 branch sits AFTER the editorial
check. Without a dedicated carve-out, an anonymous browser would load
the page (covered by the editorial-pattern bypass) but get
``401 auth_required`` from the POST as soon as the user hit "Translate
& Speak", silently breaking the demo for the unauthenticated visitors
this surface is supposed to serve.

This test pins the carve-out so a future refactor can't accidentally
re-gate the API path.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.testclient import TestClient

from meeting_scribe.middlewares import register_middlewares


@pytest.fixture(autouse=True)
def _pin_appliance(appliance_profile):
    """``hotspot_guard`` (which owns the demo allowlist carve-out) only runs on
    a WIFI_AP host. On a runner (linux-server, no AP) the guard is a no-op, so
    the negative test - an unrelated API POST must still 401 - would instead
    see a 200. Pin the appliance so the guard is live for every case here."""
    yield


def _build_guarded_app() -> FastAPI:
    """Minimal FastAPI app with the production middleware stack +
    stand-in routes for every public demo path."""
    app = FastAPI()

    @app.get("/auth")
    async def auth_page() -> HTMLResponse:
        return HTMLResponse("<html>auth gate</html>")

    @app.get("/demo")
    async def demo_no_slash():
        return HTMLResponse("<html>demo-no-slash</html>")

    @app.get("/demo/")
    async def demo_trailing_slash():
        return HTMLResponse("<html>demo-trailing-slash</html>")

    @app.get("/demo/voice-clone")
    async def demo_voice_clone_no_slash():
        return HTMLResponse("<html>demo-voice-clone-no-slash</html>")

    @app.get("/demo/voice-clone/")
    async def demo_voice_clone_canonical():
        return HTMLResponse("<html>demo-voice-clone-canonical</html>")

    @app.post("/api/demo/voice-clone")
    async def demo_voice_clone_api():
        return JSONResponse({"ok": True})

    register_middlewares(app)
    return app


def _force_setup_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same pattern as test_hotspot_guard_ipset_bridge.py - these tests
    exist to exercise the guard, not bypass it."""
    monkeypatch.setattr(
        "meeting_scribe.setup_state.is_setup_complete",
        lambda: True,
    )
    monkeypatch.delenv("SCRIBE_HOTSPOT_GUARD_BYPASS", raising=False)


@pytest.mark.parametrize(
    "method,path,expected_body",
    [
        ("GET", "/demo", "demo-no-slash"),
        ("GET", "/demo/", "demo-trailing-slash"),
        ("GET", "/demo/voice-clone", "demo-voice-clone-no-slash"),
        ("GET", "/demo/voice-clone/", "demo-voice-clone-canonical"),
    ],
)
def test_demo_page_paths_are_public(
    method: str,
    path: str,
    expected_body: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Anonymous GET to any demo page path reaches the route handler.
    No 302 to /auth, no 401 - full 200 with the expected page body."""
    _force_setup_complete(monkeypatch)
    app = _build_guarded_app()

    with TestClient(app, base_url="https://test", follow_redirects=False) as client:
        resp = client.request(method, path)

    assert resp.status_code == 200, (
        f"anonymous {method} {path} should hit the route, got "
        f"{resp.status_code} (body={resp.text!r})"
    )
    assert expected_body in resp.text


def test_demo_voice_clone_post_bypasses_auth_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The POST that powers the interactive flow - without this
    carve-out the page would render but the "Translate & Speak"
    action would return 401 auth_required for every anonymous
    visitor."""
    _force_setup_complete(monkeypatch)
    app = _build_guarded_app()

    with TestClient(app, base_url="https://test", follow_redirects=False) as client:
        resp = client.post("/api/demo/voice-clone", json={"audio_b64": "x"})

    # We want anything BUT auth_required. The handler returns 200
    # here (stub); the real handler returns 200/400/502 based on
    # input + backend availability. The carve-out's contract is
    # "don't bounce to auth"; assert that explicitly.
    assert resp.status_code != 401, (
        f"POST /api/demo/voice-clone should bypass auth gate, got "
        f"{resp.status_code} body={resp.text!r}"
    )
    body = (
        resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    )
    assert body.get("error") != "auth_required", (
        "POST should NOT receive auth_required - the demo is "
        "intentionally anonymous; see _DEMO_PUBLIC_PATHS in middlewares.py"
    )


def test_unrelated_api_post_still_gated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression guard for the carve-out scope: the bypass MUST be
    path-exact. An unrelated API POST (anything that wasn't in
    _DEMO_PUBLIC_PATHS) still gets the 401 auth_required treatment
    so a future maintainer who widens the set has to do it
    deliberately."""
    _force_setup_complete(monkeypatch)
    app = _build_guarded_app()

    @app.post("/api/some/other/path")
    async def _other():
        return JSONResponse({"ok": True})

    with TestClient(app, base_url="https://test", follow_redirects=False) as client:
        resp = client.post("/api/some/other/path", json={})
    assert resp.status_code == 401
    assert resp.json().get("error") == "auth_required"
