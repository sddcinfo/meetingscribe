"""``guest_auth.render_auth_page`` - the shared sign-in page.

The main :443 app renders the full guest-PIN + admin-password page;
the net daemon's :4443 admin surface renders an admin-only variant
(the guest form would dead-end at ``/``, which only accepts an admin
session). Both link the auth-specific stylesheet, not the retired
wizard's ``setup.css``.
"""

from __future__ import annotations

from meeting_scribe.routes.guest_auth import render_auth_page


def test_full_page_has_both_forms() -> None:
    body = render_auth_page()
    assert "/api/auth/guest-pin" in body, "guest-PIN form must be present on :443"
    assert "/api/admin/authorize" in body, "admin form must be present"


def test_admin_only_omits_guest_form() -> None:
    body = render_auth_page(admin_only=True)
    assert "/api/auth/guest-pin" not in body, "guest-PIN form must be omitted in admin-only mode"
    assert "/api/admin/authorize" in body, "admin form must still be present"


def test_admin_error_slot() -> None:
    assert "Incorrect password" not in render_auth_page()
    assert "Incorrect password" in render_auth_page(show_admin_err=True)


def test_links_auth_stylesheet_not_setup() -> None:
    body = render_auth_page()
    assert "/static/css/dist/auth.css" in body
    assert "setup.css" not in body
