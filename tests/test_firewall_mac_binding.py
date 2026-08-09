"""D3 carry-forward: the captive ipset bridges are MAC-bound.

IP membership alone is too weak to mint a session cookie: a DHCP-reused
AP IP inside the GC window would inherit the prior client's grant. So
``add_admin``/``add_guest`` record the IP's current dnsmasq-lease MAC,
the SSO mint sites trust an IP only while its live lease MAC still
matches (``is_admin_mac_bound`` / ``is_guest_mac_bound``), and ``gc_once``
evicts an entry when the lease MAC changes under it. These pin that
contract with an injected ipset seam + a synthetic leases file.
"""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Awaitable
from typing import Any

import pytest

import meeting_scribe.server_support.firewall_allowlist as fwa

_MAC_A = "aa:bb:cc:dd:ee:ff"
_MAC_B = "11:22:33:44:55:66"
_IP = "10.42.0.42"


class _Runner:
    """Async IPSET_RUNNER seam: records calls, serves canned list output."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.list_output: dict[str, str] = {}

    async def __call__(self, argv: list[str], timeout: float) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        if argv[:2] == ["ipset", "list"]:
            return subprocess.CompletedProcess(
                args=argv, returncode=0, stdout=self.list_output.get(argv[2], ""), stderr=""
            )
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")


def _run(coro: Awaitable[Any]) -> Any:
    return asyncio.run(coro)


def _lease_line(mac: str, ip: str) -> str:
    return f"1715600000 {mac} {ip} host *\n"


@pytest.fixture
def env(tmp_path, monkeypatch):
    runner = _Runner()
    leases = tmp_path / "dnsmasq.leases"
    leases.write_text(_lease_line(_MAC_A, _IP))
    monkeypatch.setattr(fwa, "IPSET_RUNNER", runner)
    monkeypatch.setattr(fwa, "is_available", lambda: True)
    monkeypatch.setattr(fwa, "LEASES_FILE", str(leases))
    monkeypatch.setattr(fwa, "BINDINGS_PATH_OVERRIDE", str(tmp_path / "bindings.json"))
    return type("Env", (), {"runner": runner, "leases": leases})


def _set_members(monkeypatch, set_name: str, ips: set[str]) -> None:
    monkeypatch.setattr(
        fwa, "_sync_list_members", lambda name: set(ips) if name == set_name else set()
    )


# ── add records the binding ───────────────────────────────────


def test_add_admin_records_lease_mac(env) -> None:
    assert _run(fwa.add_admin(_IP)) is True
    assert fwa.bound_mac(_IP) == _MAC_A


def test_add_guest_records_lease_mac(env) -> None:
    assert _run(fwa.add_guest(_IP)) is True
    assert fwa.bound_mac(_IP) == _MAC_A


def test_remove_admin_forgets_binding(env) -> None:
    _run(fwa.add_admin(_IP))
    assert fwa.bound_mac(_IP) == _MAC_A
    _run(fwa.remove_admin(_IP))
    assert fwa.bound_mac(_IP) is None


# ── mint predicate trusts only a matching live lease MAC ───────


def test_mac_bound_true_when_lease_matches(env, monkeypatch) -> None:
    _run(fwa.add_admin(_IP))
    _set_members(monkeypatch, fwa.ADMIN_SET, {_IP})
    assert fwa.is_admin_mac_bound(_IP) is True


def test_mac_bound_false_when_lease_mac_changed(env, monkeypatch) -> None:
    """A different device now holds the lease for this IP (DHCP reuse):
    the recorded MAC no longer matches, so the mint site fails closed."""
    _run(fwa.add_admin(_IP))
    _set_members(monkeypatch, fwa.ADMIN_SET, {_IP})
    env.leases.write_text(_lease_line(_MAC_B, _IP))  # IP recycled to a new MAC
    assert fwa.is_admin_mac_bound(_IP) is False


def test_mac_bound_false_when_no_binding(env, monkeypatch) -> None:
    # IP is in the set but was never bound (e.g. added before this fix).
    _set_members(monkeypatch, fwa.ADMIN_SET, {_IP})
    assert fwa.is_admin_mac_bound(_IP) is False


def test_mac_bound_false_when_leases_unreadable(env, monkeypatch) -> None:
    _run(fwa.add_admin(_IP))
    _set_members(monkeypatch, fwa.ADMIN_SET, {_IP})
    monkeypatch.setattr(fwa, "LEASES_FILE", "/nonexistent/leases")
    assert fwa.is_admin_mac_bound(_IP) is False


def test_mac_bound_false_when_not_a_member(env, monkeypatch) -> None:
    _run(fwa.add_admin(_IP))
    _set_members(monkeypatch, fwa.ADMIN_SET, set())  # evicted from the set
    assert fwa.is_admin_mac_bound(_IP) is False


def test_guest_mac_bound_mirrors_admin(env, monkeypatch) -> None:
    _run(fwa.add_guest(_IP))
    _set_members(monkeypatch, fwa.GUEST_SET, {_IP})
    assert fwa.is_guest_mac_bound(_IP) is True
    env.leases.write_text(_lease_line(_MAC_B, _IP))
    assert fwa.is_guest_mac_bound(_IP) is False


# ── gc evicts on MAC change + forgets stale bindings ───────────


def test_gc_prunes_entry_when_lease_mac_changed(env) -> None:
    _run(fwa.add_admin(_IP))  # binds _IP -> _MAC_A
    env.runner.list_output[fwa.ADMIN_SET] = f"add {fwa.ADMIN_SET} {_IP}\n"
    # The IP is still leased, but now to a different device.
    env.leases.write_text(_lease_line(_MAC_B, _IP))

    result = _run(fwa.gc_once(leases_path=str(env.leases)))

    assert result["admins_pruned"] == 1
    del_calls = [c for c in env.runner.calls if c[:2] == ["ipset", "del"]]
    assert {c[3] for c in del_calls} == {_IP}
    # And the now-stale binding is forgotten.
    assert fwa.bound_mac(_IP) is None


def test_gc_keeps_entry_when_lease_mac_matches(env) -> None:
    _run(fwa.add_admin(_IP))
    env.runner.list_output[fwa.ADMIN_SET] = f"add {fwa.ADMIN_SET} {_IP}\n"
    result = _run(fwa.gc_once(leases_path=str(env.leases)))
    assert result["admins_pruned"] == 0
    assert fwa.bound_mac(_IP) == _MAC_A


def test_gc_forgets_orphan_binding(env) -> None:
    # A binding whose IP is in neither set is dropped on the next tick.
    fwa.record_binding(_IP, _MAC_A)
    env.runner.list_output[fwa.ADMIN_SET] = ""
    env.runner.list_output[fwa.GUEST_SET] = ""
    _run(fwa.gc_once(leases_path=str(env.leases)))
    assert fwa.bound_mac(_IP) is None


# ── leases read survives the root-only NetworkManager dir ──────
#
# The server runs as the operator account, but NM's shared-dnsmasq
# leases dir is ``0700 root``. A bare ``open`` is denied, so without the
# privileged fallback ``current_lease_mac`` would return None for every
# IP and EVERY guest/admin mint would fail closed (a dead captive
# portal). These pin the sudo fallback.


def test_read_leases_falls_back_to_sudo_when_open_denied(monkeypatch) -> None:
    calls: list[list[str]] = []

    def _denied_open(*_a, **_k):
        raise PermissionError(13, "Permission denied")

    def _fake_run(argv, **_k):
        calls.append(list(argv))
        return subprocess.CompletedProcess(
            argv, returncode=0, stdout=_lease_line(_MAC_A, _IP), stderr=""
        )

    monkeypatch.setattr("builtins.open", _denied_open)
    monkeypatch.setattr(fwa.subprocess, "run", _fake_run)

    text = fwa._read_leases_text("/var/lib/NetworkManager/dnsmasq-wlP9s9.leases")
    assert text is not None and _MAC_A in text
    assert calls and calls[0][:3] == ["sudo", "-n", "cat"]


def test_current_lease_mac_resolves_via_sudo_fallback(monkeypatch) -> None:
    def _denied_open(*_a, **_k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("builtins.open", _denied_open)
    monkeypatch.setattr(
        fwa.subprocess,
        "run",
        lambda argv, **_k: subprocess.CompletedProcess(
            argv, returncode=0, stdout=_lease_line(_MAC_A, _IP), stderr=""
        ),
    )
    assert fwa.current_lease_mac(_IP, leases_path="/root-only/leases") == _MAC_A


def test_read_leases_missing_file_skips_sudo(monkeypatch) -> None:
    # A missing leases file (AP down) returns None WITHOUT a privileged
    # spawn: only a denied read is worth escalating.
    ran: list[int] = []
    monkeypatch.setattr(fwa.subprocess, "run", lambda *_a, **_k: ran.append(1))
    assert fwa._read_leases_text("/no/such/leases") is None
    assert ran == []


def test_read_leases_none_when_sudo_fails(monkeypatch) -> None:
    def _denied_open(*_a, **_k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("builtins.open", _denied_open)
    monkeypatch.setattr(
        fwa.subprocess,
        "run",
        lambda argv, **_k: subprocess.CompletedProcess(argv, returncode=1, stdout="", stderr="x"),
    )
    assert fwa._read_leases_text("/root-only/leases") is None
