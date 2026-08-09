"""Tiered auth: OPEN routes are walk-up on an auth-off host, PRIVILEGED
routes (shell, screen, admin API, terminal) require a cookie on EVERY host.

This is the P0 protection: a passwordless LAN box must never expose its
PTY terminal / screen share / host-control API to an unauthenticated client.
Classification is fail-closed (anything not explicitly OPEN is privileged).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from meeting_scribe import device_identity
from meeting_scribe import host_profile as hp
from meeting_scribe.host_profile import GB10, LINUX_SERVER
from meeting_scribe.runtime import state
from meeting_scribe.server_support import admin_guard


def _req(path, method="GET", cookie=None):
    cookies = {"scribe_admin": cookie} if cookie else {}
    return SimpleNamespace(url=SimpleNamespace(path=path), method=method, cookies=cookies)


PRIVILEGED = [
    ("/api/ws/terminal", "GET"),
    ("/api/ws/admin", "GET"),
    ("/api/ws/screen/present", "GET"),
    ("/api/ws/screen/desktop", "GET"),
    ("/present", "GET"),
    ("/desktop", "GET"),
    ("/api/admin/settings", "GET"),
    ("/api/admin/bt/connect", "POST"),
    ("/api/admin/wan/up", "POST"),
    ("/api/terminal/sessions", "GET"),
    ("/api/meeting/factory-reset", "POST"),  # unknown mutation -> fail-closed privileged
    ("/api/meeting/start", "PUT"),  # unsafe method not in the open set
]

OPEN = [
    ("/", "GET"),
    ("/auth", "GET"),
    ("/api/status", "GET"),
    ("/api/languages", "GET"),
    ("/api/meetings", "GET"),
    ("/api/diag/issues", "GET"),
    ("/api/ws", "GET"),
    ("/api/ws/view", "GET"),
    ("/api/ws/audio-out", "GET"),
    ("/api/meeting/start", "POST"),
    ("/api/meeting/stop", "POST"),
]


@pytest.mark.parametrize("path,method", PRIVILEGED)
def test_privileged_classification(path, method):
    assert admin_guard.is_open_route(_req(path, method)) is False


@pytest.mark.parametrize("path,method", OPEN)
def test_open_classification(path, method):
    assert admin_guard.is_open_route(_req(path, method)) is True


@pytest.fixture
def _signer(monkeypatch):
    class _S:
        def verify(self, c):
            return c == "valid"

    monkeypatch.setattr(state, "_terminal_cookie_signer", _S(), raising=False)


def _profile(monkeypatch, name):
    monkeypatch.setattr(hp, "_identity_profile", lambda: name)
    monkeypatch.setattr(hp, "_read_machine_profile", lambda: None)
    monkeypatch.delenv("SCRIBE_PROFILE", raising=False)
    monkeypatch.delenv("SCRIBE_AUTH_REQUIRED", raising=False)
    hp.reset_host_profile_cache()
    device_identity.auth_required.cache_clear()


@pytest.mark.parametrize("path,method", PRIVILEGED)
def test_privileged_needs_cookie_on_linux_server(monkeypatch, _signer, path, method):
    _profile(monkeypatch, LINUX_SERVER)  # auth-off default
    assert admin_guard.has_admin_session(_req(path, method)) is False
    assert admin_guard.has_admin_session(_req(path, method, cookie="valid")) is True


@pytest.mark.parametrize("path,method", OPEN)
def test_open_passes_without_cookie_on_linux_server(monkeypatch, _signer, path, method):
    _profile(monkeypatch, LINUX_SERVER)
    assert admin_guard.has_admin_session(_req(path, method)) is True


@pytest.mark.parametrize("path,method", PRIVILEGED + OPEN)
def test_gb10_full_gate_needs_cookie(monkeypatch, _signer, path, method):
    _profile(monkeypatch, GB10)  # auth-on: cookie for everything
    assert admin_guard.has_admin_session(_req(path, method)) is False
    assert admin_guard.has_admin_session(_req(path, method, cookie="valid")) is True
