"""Subdir-scoped fixtures for the wifi_wan orchestrator suite.

These autouse fixtures (isolated_stamps + the self-scoping
stub_phase3_preflight) were module-local in the former
tests/test_wifi_wan.py; hoisting them into a conftest under tests/wifi_wan/
keeps them scoped to ONLY this directory's tests (not global) while the
suite is split across two modules to stay under the size ceiling.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from _helpers import FakeRunner

import meeting_scribe.wifi_wan as wifi_wan
from meeting_scribe.server_support import secrets


@pytest.fixture(autouse=True)
def isolated_stamps(tmp_path: Path, monkeypatch):
    """Per-test sidecar JSON path for the psk-ref / psk-hash stamps.

    The production helper ``_stamps_path`` reads ``XDG_STATE_HOME`` /
    ``$HOME/.local/state/meeting-scribe`` and would leak across tests. The
    ``_STAMPS_PATH_OVERRIDE`` module attribute is the documented test seam.
    """
    stamps = tmp_path / "wan-stamps.json"
    monkeypatch.setattr(wifi_wan, "_STAMPS_PATH_OVERRIDE", stamps)
    return stamps


@pytest.fixture
def fresh_settings(tmp_path: Path, monkeypatch):
    """Pin settings_store to a per-test JSON file."""
    settings_path = tmp_path / "settings.json"
    import meeting_scribe.server_support.settings_store as store

    monkeypatch.setattr(store, "SETTINGS_OVERRIDE_FILE", settings_path)
    monkeypatch.setattr(store, "_settings_cache", None)
    monkeypatch.setattr(store, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(store, "_legacy_migration_attempted", False)
    return store


@pytest.fixture
def stub_psk_resolver(monkeypatch):
    """Hand back a deterministic PSK without invoking decrypt-creds.sh."""

    def _resolve(psk_ref: str) -> str:
        return f"plaintext-for-{psk_ref}"

    monkeypatch.setattr(secrets, "resolve_psk", _resolve)
    return _resolve


@pytest.fixture
def fake_runner(monkeypatch):
    runner = FakeRunner()
    monkeypatch.setattr(wifi_wan, "NMCLI_RUNNER", runner)
    return runner


@pytest.fixture
def stub_sta_iface_ensure(monkeypatch):
    """Pretend the wlan_sta virtual interface is always available."""

    async def _ensure(**_kwargs):
        return True

    monkeypatch.setattr("meeting_scribe.wifi_sta.sta_iface_ensure", _ensure)


@pytest.fixture(autouse=True)
def stub_phase3_preflight(monkeypatch, request):
    """Default Phase 3 preflight stub for the existing wan_up suite.

    The new ``wan_up`` runs a scan-driven BSS preflight + AP retune
    check before any nmcli mutation. The legacy tests in this file
    weren't written with that in mind - they care about the diff /
    add / modify argv shape, not the channel coexistence story.

    Strategy: bypass the preflight by stubbing the three integration
    points (``choose_target_bss``, ``runtime_ap_channel``,
    ``_read_sta_link_info``) so they NEVER consult ``scan_upstream``.
    This leaves ``scan_upstream`` itself untouched.

    Auto-scoping rule: the stub applies ONLY to tests that request
    the ``stub_sta_iface_ensure`` fixture. That fixture is the proxy
    for "this test goes through ``wan_up``" - every wan_up test in
    this module declares it; scan-parser tests don't. No pytest
    marker required (markers must be wired into a CI lane policy,
    which this fixture-opt-out doesn't fit).

    Specific Phase-3 tests with their own scenarios live in:
      * tests/test_wifi_coord.py
      * tests/test_wifi_wan_channel.py
      * tests/test_wifi_wan_bss_drift.py
    """
    if "stub_sta_iface_ensure" not in request.fixturenames:
        return

    import meeting_scribe.wifi as wifi_mod

    def _choose_target(entries, *, profile_bssid, profile_band, allow_weak_signal=False):
        # Synthesise a TargetBss from whatever profile this wan_up call
        # is processing. The stub avoids touching scan_upstream entirely
        # - we don't need a realistic scan; the diff/add/modify tests
        # only care that wan_up gets past the preflight.
        ssid = "stub-target"
        # If profile_bssid is set, respect it; else use a placeholder.
        bssid = (profile_bssid or "aa:bb:cc:00:00:01").lower()
        # 5 GHz default (matches the runtime_ap_channel stub below so
        # the retune is skipped as "already_on_target").
        return wifi_wan.TargetBss(ssid=ssid, bssid=bssid, band="a", channel=44, signal_dbm=-50.0)

    async def _ap_channel():
        return 44

    async def _station_count():
        return 0

    async def _sta_link_info():
        # Default: not associated - the post-association verify
        # short-circuits to None (treated as soft pass).
        return None

    monkeypatch.setattr(wifi_wan, "choose_target_bss", _choose_target)
    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)
    monkeypatch.setattr(wifi_mod, "runtime_ap_station_count", _station_count)
    monkeypatch.setattr(wifi_wan, "_read_sta_link_info", _sta_link_info)


@pytest.fixture
def stub_reconcile(monkeypatch):
    """Capture reconcile-hook invocations without running the real fn."""

    counter = {"calls": 0}

    async def _stub():
        counter["calls"] += 1

    monkeypatch.setattr(wifi_wan, "RECONCILE_HOOK", _stub)
    return counter
