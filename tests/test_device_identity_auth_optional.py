"""auth_required delegates the profile-level default to host_profile.

The DMI/identity decision moved to host_profile (product/board, not vendor);
device_identity.auth_required is now a thin delegate with the
SCRIBE_AUTH_REQUIRED override preserved. The real per-route protection is the
tiered auth (see test_route_auth_tiers); this file only pins the default and
the override.
"""

from __future__ import annotations

import pytest

from meeting_scribe import device_identity
from meeting_scribe import host_profile as hp
from meeting_scribe.host_profile import GB10, LINUX_SERVER


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv("SCRIBE_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("SCRIBE_PROFILE", raising=False)
    monkeypatch.setattr(hp, "_read_machine_profile", lambda: None)
    device_identity.auth_required.cache_clear()
    hp.reset_host_profile_cache()
    yield
    device_identity.auth_required.cache_clear()
    hp.reset_host_profile_cache()


def _identity(monkeypatch, name):
    monkeypatch.setattr(hp, "_identity_profile", lambda: name)
    device_identity.auth_required.cache_clear()
    hp.reset_host_profile_cache()


def test_gb10_default_requires_auth(monkeypatch):
    _identity(monkeypatch, GB10)
    assert device_identity.auth_required() is True


def test_linux_server_default_no_auth(monkeypatch):
    _identity(monkeypatch, LINUX_SERVER)
    assert device_identity.auth_required() is False


def test_env_override_forces_auth_on_linux_server(monkeypatch):
    _identity(monkeypatch, LINUX_SERVER)
    monkeypatch.setenv("SCRIBE_AUTH_REQUIRED", "1")
    device_identity.auth_required.cache_clear()
    assert device_identity.auth_required() is True


def test_env_override_disables_auth_on_gb10(monkeypatch):
    _identity(monkeypatch, GB10)
    monkeypatch.setenv("SCRIBE_AUTH_REQUIRED", "0")
    device_identity.auth_required.cache_clear()
    assert device_identity.auth_required() is False
