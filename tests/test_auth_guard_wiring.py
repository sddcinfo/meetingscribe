"""The universal re-auth guard must be wired onto authed app pages only.

meeting-scribe rotates its per-boot HMAC auth subkey on every service restart,
so an existing session needs re-auth afterwards. ``static/js/auth-guard.js``
probes /api/status early and hard-redirects to /auth on a 401/403, covering the
cases the app's own status poll misses (popout windows, an early bootstrap
throw). It must load on authenticated pages, and must NOT load on public pages
(which legitimately 401 on /api/status and would be wrongly bounced to sign-in).
"""

from __future__ import annotations

from pathlib import Path

_STATIC = Path(__file__).resolve().parents[1] / "static"
_GUARD_SRC = "/static/js/auth-guard.js"

# Interactive, cookie-authed app pages. Popouts are these same pages with
# ?popout=..., so guarding the page covers its popout windows too.
_AUTHED_PAGES = ("desktop", "guest", "reader", "present", "net-daemon-shell")

# Anonymous pages: /api/status 401s for them by design, so they must never load
# the guard (it would redirect a public visitor to /auth).
_PUBLIC_PAGES = ("how-it-works", "benchmarking", "hardware-scaling")


def test_guard_script_exists() -> None:
    assert (_STATIC / "js" / "auth-guard.js").is_file()


def test_authed_pages_load_the_guard() -> None:
    for page in _AUTHED_PAGES:
        html = (_STATIC / f"{page}.html").read_text(encoding="utf-8")
        assert _GUARD_SRC in html, f"{page}.html must load the re-auth guard"


def test_public_pages_do_not_load_the_guard() -> None:
    for page in _PUBLIC_PAGES:
        path = _STATIC / f"{page}.html"
        if path.exists():
            html = path.read_text(encoding="utf-8")
            assert _GUARD_SRC not in html, (
                f"{page}.html is public; the guard must not bounce it to /auth"
            )


def test_guard_logic_redirects_on_auth_failure_and_skips_kiosk() -> None:
    src = (_STATIC / "js" / "auth-guard.js").read_text(encoding="utf-8")
    assert "/api/status" in src  # the probe
    assert "401" in src and "403" in src  # the auth-failure signal
    assert 'location.replace("/auth' in src  # the redirect
    assert "kiosk" in src  # output-only HDMI kiosk is excluded
