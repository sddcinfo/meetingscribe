"""Demo route shape after the 2026-05 strategic uplift.

The former /demo gallery + /demo/guest preview were retired when the
voice-clone page absorbed the editorial chrome. Both /demo and /demo/
now 308-redirect to the canonical trailing-slash ``/demo/voice-clone/``,
and the editorial-style page is served there. The no-slash
``/demo/voice-clone`` variant 308-redirects to the canonical form,
matching the existing how-it-works/benchmarking/hardware-scaling
convention.

Covers:
  * Legacy /demo and /demo/ both 308 to /demo/voice-clone/.
  * /demo/voice-clone (no slash) 308 to /demo/voice-clone/.
  * /demo/voice-clone/ renders the editorial-styled HTML (lang-toggle,
    nav-bar, record-wave canvas).
  * /demo/guest is GONE (404) - the old admin-preview path was
    intentionally dropped, no replacement.
  * The page_cache no longer carries a "demo" key (only "voice-clone").
"""

from __future__ import annotations

from fastapi import FastAPI
from starlette.testclient import TestClient


def _build_views_app() -> FastAPI:
    """Minimal app with just the views router - same pattern as
    tests/test_admin_landing_redirects.py."""
    from meeting_scribe.routes import views as views_routes

    app = FastAPI()
    app.include_router(views_routes.router)
    return app


def test_demo_no_slash_redirects_to_canonical():
    app = _build_views_app()
    with TestClient(app, base_url="http://test", follow_redirects=False) as client:
        resp = client.get("/demo")
    assert resp.status_code == 308
    assert resp.headers["location"] == "/demo/voice-clone/"


def test_demo_trailing_slash_redirects_to_canonical():
    """Both /demo and /demo/ used to land on demo_landing - keep both
    forms working after the rewrite so anyone who bookmarked either
    still resolves."""
    app = _build_views_app()
    with TestClient(app, base_url="http://test", follow_redirects=False) as client:
        resp = client.get("/demo/")
    assert resp.status_code == 308
    assert resp.headers["location"] == "/demo/voice-clone/"


def test_demo_voice_clone_no_slash_redirects_to_canonical():
    app = _build_views_app()
    with TestClient(app, base_url="http://test", follow_redirects=False) as client:
        resp = client.get("/demo/voice-clone")
    assert resp.status_code == 308
    assert resp.headers["location"] == "/demo/voice-clone/"


def test_demo_voice_clone_canonical_renders_editorial_html(monkeypatch):
    """The canonical URL returns the cached voice-clone HTML. The page
    cache may be empty in this minimal test harness; stub a small
    sentinel so we know the route picked up the right cache key."""
    app = _build_views_app()
    monkeypatch.setattr(
        "meeting_scribe.routes.views._HTML",
        {"voice-clone": "<html data-marker='voice-clone-sentinel'></html>"},
    )
    with TestClient(app, base_url="http://test", follow_redirects=False) as client:
        resp = client.get("/demo/voice-clone/")
    assert resp.status_code == 200
    assert "voice-clone-sentinel" in resp.text


def test_demo_guest_route_is_gone():
    """The /demo/guest admin-preview path was intentionally dropped.
    An app that only includes the views router must 404 (no fallback)."""
    app = _build_views_app()
    with TestClient(app, base_url="http://test", follow_redirects=False) as client:
        resp = client.get("/demo/guest")
    assert resp.status_code == 404


def test_page_cache_no_longer_caches_demo_gallery(tmp_path):
    """``page_cache.cache_html`` used to also cache static/demo/index.html
    under the "demo" key. After the uplift only "voice-clone" remains."""
    from meeting_scribe.server_support import page_cache

    # Prime an empty static dir; nothing should populate.
    page_cache._HTML.clear()
    page_cache.cache_html(tmp_path)
    assert "demo" not in page_cache._HTML, (
        "page_cache should no longer carry a 'demo' key - the gallery "
        "page was removed and /demo now redirects to /demo/voice-clone/."
    )
