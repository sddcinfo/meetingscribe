"""Host-profile detection: identity-authoritative, fail-closed reconciliation.

Hardware is faked by monkeypatching the identity primitives (the in-process
seam the review requires); no production env var can elevate a host to gb10.
"""

from __future__ import annotations

import pytest

from meeting_scribe import host_profile as hp
from meeting_scribe.host_profile import GB10, LINUX_SERVER, MACOS, Cap, HostProfileError


@pytest.fixture(autouse=True)
def _clear_cache_and_env(monkeypatch):
    monkeypatch.delenv("SCRIBE_PROFILE", raising=False)
    monkeypatch.setattr(hp, "_read_machine_profile", lambda: None)
    hp.reset_host_profile_cache()
    yield
    hp.reset_host_profile_cache()


def _fake_identity(monkeypatch, name):
    monkeypatch.setattr(hp, "_identity_profile", lambda: name)
    hp.reset_host_profile_cache()


def test_identity_gb10(monkeypatch):
    _fake_identity(monkeypatch, GB10)
    p = hp.get_host_profile()
    assert p.name == GB10 and p.auth_required is True
    assert p.has(Cap.WIFI_AP) and p.has(Cap.K3S) and p.backend_launcher == "k3s"


def test_identity_linux_server(monkeypatch):
    _fake_identity(monkeypatch, LINUX_SERVER)
    monkeypatch.setattr(
        hp.shutil, "which", lambda b: "/usr/bin/" + b if b == "bluetoothctl" else None
    )
    hp.reset_host_profile_cache()
    p = hp.get_host_profile()
    assert p.name == LINUX_SERVER and p.auth_required is False
    assert not p.has(Cap.WIFI_AP) and p.has(Cap.BLUEZ) and not p.has(Cap.NETWORKMANAGER)


def test_env_may_reduce_gb10_to_linux_server(monkeypatch):
    _fake_identity(monkeypatch, GB10)
    monkeypatch.setenv("SCRIBE_PROFILE", LINUX_SERVER)
    hp.reset_host_profile_cache()
    assert hp.get_host_profile().name == LINUX_SERVER


def test_env_cannot_elevate_to_gb10(monkeypatch):
    _fake_identity(monkeypatch, LINUX_SERVER)
    monkeypatch.setenv("SCRIBE_PROFILE", GB10)
    hp.reset_host_profile_cache()
    with pytest.raises(HostProfileError, match="refusing to select gb10"):
        hp.get_host_profile()


def test_file_env_disagreement_is_hard_error(monkeypatch):
    _fake_identity(monkeypatch, LINUX_SERVER)
    monkeypatch.setattr(hp, "_read_machine_profile", lambda: LINUX_SERVER)
    monkeypatch.setenv("SCRIBE_PROFILE", MACOS)
    hp.reset_host_profile_cache()
    with pytest.raises(HostProfileError, match="disagreement"):
        hp.get_host_profile()


def test_unknown_profile_value_rejected(monkeypatch):
    _fake_identity(monkeypatch, LINUX_SERVER)
    monkeypatch.setenv("SCRIBE_PROFILE", "raspberrypi")
    hp.reset_host_profile_cache()
    with pytest.raises(HostProfileError, match="unknown host profile"):
        hp.get_host_profile()


def test_linux_server_is_k3s_only(monkeypatch):
    # User directive: no podman anywhere; linux-server serves via k3s only.
    _fake_identity(monkeypatch, LINUX_SERVER)
    monkeypatch.setattr(hp.shutil, "which", lambda b: None)
    hp.reset_host_profile_cache()
    p = hp.get_host_profile()
    assert p.has(Cap.K3S) and p.backend_launcher == "k3s"
