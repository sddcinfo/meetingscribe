"""Capability-by-profile frozen contract + the permitted-vs-ready separation.

The fixture pins, per profile, the capabilities that must ALWAYS be permitted
and those that must NEVER be permitted regardless of which binaries are
installed. It is the regression guard for the immutable-identity rule: a
non-appliance host can never acquire an appliance-only capability (wifi_ap /
dell_identity / mdns), even on a box that happens to have every probe binary on
PATH. Hardware is faked via the monkeypatch identity seam, never a real env var.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from meeting_scribe import host_profile as hp
from meeting_scribe.host_profile import GB10, LINUX_SERVER, MACOS, Cap
from meeting_scribe.server_support import capability_gate as cg

_EXPECTED = json.loads(
    (Path(__file__).parent / "fixtures" / "capability_by_profile.json").read_text()
)
_ALL_CAPS = tuple(v for k, v in vars(Cap).items() if not k.startswith("_") and isinstance(v, str))


def _use_profile(monkeypatch, name, *, all_binaries=True):
    monkeypatch.setattr(hp, "_identity_profile", lambda: name)
    monkeypatch.setattr(hp, "_read_machine_profile", lambda: None)
    monkeypatch.delenv("SCRIBE_PROFILE", raising=False)
    # linux-server probes binaries live; force every probe on (or off) so the
    # invariants are tested at their strongest, decoupled from the test host.
    monkeypatch.setattr(
        hp.shutil, "which", (lambda b: f"/usr/bin/{b}") if all_binaries else (lambda b: None)
    )
    hp.reset_host_profile_cache()


@pytest.mark.parametrize("profile", [GB10, LINUX_SERVER, MACOS])
def test_capability_invariants_frozen(monkeypatch, profile):
    _use_profile(monkeypatch, profile, all_binaries=True)
    caps = hp.get_host_profile().capabilities
    spec = _EXPECTED[profile]
    for cap in spec["always"]:
        assert cap in caps, f"{profile}: expected {cap} permitted"
    for cap in spec["never"]:
        assert cap not in caps, (
            f"{profile}: {cap} must never be permitted (even with all binaries present)"
        )


@pytest.mark.parametrize("profile", [GB10, LINUX_SERVER, MACOS])
def test_permitted_by_profile_matches_caps(monkeypatch, profile):
    _use_profile(monkeypatch, profile, all_binaries=True)
    caps = hp.get_host_profile().capabilities
    for cap in _ALL_CAPS:
        assert cg.permitted_by_profile(cap) == (cap in caps)


def test_never_set_holds_without_binaries(monkeypatch):
    # linux-server with NO probe binaries: k3s (asserted unconditionally) stays
    # permitted, and the never-set still holds.
    _use_profile(monkeypatch, LINUX_SERVER, all_binaries=False)
    caps = hp.get_host_profile().capabilities
    assert Cap.K3S in caps
    for cap in _EXPECTED[LINUX_SERVER]["never"]:
        assert cap not in caps


def test_ready_not_permitted_is_unavailable(monkeypatch):
    _use_profile(monkeypatch, LINUX_SERVER, all_binaries=True)
    ok, reason = cg.ready(Cap.WIFI_AP)
    assert ok is False and "linux-server" in reason
    # a mutation gets 503; a read gets a 200 degraded envelope (never a bare 200)
    assert cg.capability_unavailable(Cap.WIFI_AP, feature="AP bring-up").status_code == 503
    degraded = cg.capability_degraded(Cap.WIFI_AP)
    assert degraded.status_code == 200


def test_ready_presence_only_cap_true_when_permitted(monkeypatch):
    _use_profile(monkeypatch, GB10, all_binaries=True)
    # presence-only caps have no live socket probe: permitted -> ready True.
    for cap in (Cap.SDDC_CLI, Cap.NVIDIA_SMI, Cap.K3S):
        ok, reason = cg.ready(cap)
        assert ok is True and reason == ""
    assert cg.capability_unavailable(Cap.K3S) is None
    assert cg.capability_degraded(Cap.K3S) is None
