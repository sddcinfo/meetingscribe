"""``net_daemon.reconciler`` - boot + periodic reconciliation.

The reconciler is the daemon's heart: it brings the AP up at boot
(synchronously, so the HTTP listeners can bind 10.42.0.1), then
ticks every 30s repairing any STA drift. These tests stub the wifi
modules so the suite runs without nmcli / iw shellouts.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.fixture
def stub_wifi(monkeypatch):
    """Stub every wifi.* surface the reconciler touches."""
    calls: dict[str, list] = {
        "wifi_up": [],
        "sweep_foreign": [],
        "build_config": [],
    }

    def _build_config(mode: str, **kwargs):
        calls["build_config"].append({"mode": mode, **kwargs})
        # Return a tuple-shaped sentinel the dataclasses.replace path
        # can handle. The real WifiConfig has channel + band fields;
        # mimic that shape so _admin_cfg_aligned_to_sta works.
        from dataclasses import dataclass

        @dataclass(frozen=True)
        class _StubCfg:
            mode: str
            channel: int = 36
            band: str = "a"

        return _StubCfg(mode=mode)

    async def _wifi_up(cfg):
        calls["wifi_up"].append(cfg)

    def _sweep_foreign():
        # No foreign profiles by default. Tests that want a sweep
        # outcome monkey-patch this to return a list of names.
        calls["sweep_foreign"].append(True)
        return []

    async def _station_count_or_unknown():
        # Default: no AP clients connected, so the STA chase is not deferred.
        # Tests that exercise the client gate override this.
        return 0

    import meeting_scribe.wifi as wifi_mod

    monkeypatch.setattr(wifi_mod, "build_config", _build_config)
    monkeypatch.setattr(wifi_mod, "wifi_up", _wifi_up)
    monkeypatch.setattr(wifi_mod, "_sweep_foreign_profiles_on_ap_iface", _sweep_foreign)
    monkeypatch.setattr(wifi_mod, "runtime_ap_station_count_or_unknown", _station_count_or_unknown)
    # AP is up by default (authoritative liveness probe). Sync callable taking
    # bypass_cache=, reached by the reconciler as _wifi._nmcli_ap_is_active and
    # run off-thread via asyncio.to_thread. Down-tests override to False.
    monkeypatch.setattr(wifi_mod, "_nmcli_ap_is_active", lambda **kw: True)
    return calls


@pytest.fixture(autouse=True)
def _reset_sta_backoff():
    """Reset the module-level backoffs between tests (they persist across
    reconcile_once calls by design, so isolate them here)."""
    from meeting_scribe.net_daemon import reconciler

    reconciler._sta_chase_backoff.record_success()
    reconciler._ap_heal_backoff.record_success()
    yield
    reconciler._sta_chase_backoff.record_success()
    reconciler._ap_heal_backoff.record_success()


@pytest.fixture
def stub_sta_link_none(monkeypatch):
    """Default: no STA associated → AP picks the operator-stored channel."""

    async def _read():
        return None

    import meeting_scribe.wifi_wan as ww

    monkeypatch.setattr(ww, "_read_sta_link_info", _read)


@pytest.fixture
def fresh_settings(tmp_path, monkeypatch):
    """Per-test settings.json override."""
    settings_path = tmp_path / "settings.json"
    import meeting_scribe.server_support.settings_store as store

    monkeypatch.setattr(store, "SETTINGS_OVERRIDE_FILE", settings_path)
    monkeypatch.setattr(store, "_settings_cache", None)
    monkeypatch.setattr(store, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(store, "_legacy_migration_attempted", True)
    return store


# ─── boot_reconcile ────────────────────────────────────────────


def test_boot_reconcile_default_admin_mode(stub_wifi, stub_sta_link_none, fresh_settings) -> None:
    """Default settings (no wifi_mode persisted) → wifi_up('admin')."""
    from meeting_scribe.net_daemon.reconciler import boot_reconcile

    _run(boot_reconcile())
    assert len(stub_wifi["wifi_up"]) == 1
    assert stub_wifi["build_config"][0]["mode"] == "admin"


def test_boot_reconcile_off_skips(stub_wifi, stub_sta_link_none, fresh_settings) -> None:
    """``wifi_mode=off`` → no bring-up. Operator intent respected."""
    fresh_settings._save_settings_override({"wifi_mode": "off"})
    from meeting_scribe.net_daemon.reconciler import boot_reconcile

    _run(boot_reconcile())
    assert stub_wifi["wifi_up"] == []


def test_boot_reconcile_unknown_mode_falls_back_to_admin(
    stub_wifi, stub_sta_link_none, fresh_settings
) -> None:
    """Junk mode (typo, stale ``meeting`` value) → defaults to admin."""
    fresh_settings._save_settings_override({"wifi_mode": "garbage"})
    from meeting_scribe.net_daemon.reconciler import boot_reconcile

    _run(boot_reconcile())
    assert len(stub_wifi["wifi_up"]) == 1


def test_boot_reconcile_aligns_ap_to_active_sta(stub_wifi, fresh_settings, monkeypatch) -> None:
    """STA already on ch 44 → AP cfg overridden to ch 44 (band a).

    Single-radio MT7925 invariant: AP and STA share one wiphy, so the
    AP cfg's stored channel is moot when the STA is holding the radio.
    """

    async def _link():
        # ch 44 == 5220 MHz (non-DFS UNII-1). Frequency is authoritative.
        return {"channel": 44, "freq_mhz": 5220, "bssid": "aa:bb:cc:00:00:01"}

    import meeting_scribe.wifi_wan as ww

    monkeypatch.setattr(ww, "_read_sta_link_info", _link)

    from meeting_scribe.net_daemon.reconciler import boot_reconcile

    _run(boot_reconcile())
    cfg = stub_wifi["wifi_up"][0]
    # dataclasses.replace produced a new instance with overridden fields.
    assert cfg.channel == 44
    assert cfg.band == "a"


def test_boot_reconcile_sweep_foreign_logged(
    stub_wifi, stub_sta_link_none, fresh_settings, monkeypatch, caplog
) -> None:
    """When the foreign-profile sweep returns names, the warning fires.

    Operators need a loud log line so a hijack is visible in journalctl
    without diffing nmcli output.
    """
    import meeting_scribe.wifi as wifi_mod

    def _sweep_returns_names():
        return ["__ms_test_hijack"]

    monkeypatch.setattr(wifi_mod, "_sweep_foreign_profiles_on_ap_iface", _sweep_returns_names)
    caplog.set_level("WARNING")
    from meeting_scribe.net_daemon.reconciler import boot_reconcile

    _run(boot_reconcile())
    assert any("__ms_test_hijack" in rec.message for rec in caplog.records)


def test_boot_reconcile_propagates_bring_up_failure(
    stub_wifi, stub_sta_link_none, fresh_settings, monkeypatch
) -> None:
    """If wifi_up raises, boot_reconcile raises - daemon should exit
    non-zero so systemd's Restart=on-failure kicks in."""

    async def _fail(cfg):
        raise RuntimeError("regdomain rejected channel")

    import meeting_scribe.wifi as wifi_mod

    monkeypatch.setattr(wifi_mod, "wifi_up", _fail)
    from meeting_scribe.net_daemon.reconciler import boot_reconcile

    with pytest.raises(RuntimeError, match="regdomain"):
        _run(boot_reconcile())


# ─── reconcile_once (periodic tick) ────────────────────────────


def test_reconcile_once_no_op_when_steady(stub_wifi, monkeypatch, fresh_settings) -> None:
    """AP up + active profile + STA associated → no actions taken."""

    async def _ap_channel():
        return 44

    async def _read_link():
        return {"channel": 44, "bssid": "aa:bb:cc:00:00:01"}

    import meeting_scribe.wifi as wifi_mod
    import meeting_scribe.wifi_wan as ww

    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)
    monkeypatch.setattr(wifi_mod, "_ms_fw_present", lambda: True)
    monkeypatch.setattr(ww, "_read_sta_link_info", _read_link)
    fresh_settings._save_settings_override(
        {"wan_active_profile_id": "12345678-1234-4567-8901-123456789abc"}
    )

    from meeting_scribe.net_daemon import reconciler

    summary = _run(reconciler.reconcile_once())
    assert summary["actions"] == []
    assert summary["ap"] == "ch=44"
    assert "associated" in summary["sta"]


def test_reconcile_once_reruns_boot_when_ap_down(
    stub_wifi, stub_sta_link_none, monkeypatch, fresh_settings
) -> None:
    """AP profile not active → reconcile_once re-runs boot_reconcile.

    Down is driven by the authoritative ``_nmcli_ap_is_active`` probe: False
    on the first read (outage), True after the heal.
    """
    probe = {"calls": 0}

    def _ap_active(**kw):
        probe["calls"] += 1
        return probe["calls"] > 1  # first read down, then healed

    async def _ap_channel():
        return 44

    import meeting_scribe.wifi as wifi_mod

    monkeypatch.setattr(wifi_mod, "_nmcli_ap_is_active", _ap_active)
    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)

    from meeting_scribe.net_daemon import reconciler

    summary = _run(reconciler.reconcile_once())
    assert "ap_restart" in summary["actions"]
    # boot_reconcile ran → wifi_up was called.
    assert len(stub_wifi["wifi_up"]) >= 1
    assert summary["ap"] == "ch=44"


def test_reconcile_once_arms_backoff_when_boot_reconcile_raises(
    stub_wifi, stub_sta_link_none, monkeypatch, fresh_settings
) -> None:
    """boot_reconcile raising during an AP heal (the dominant failure is the 45s
    activation timeout) must ARM the AP-heal backoff. Before the fix the raise
    jumped past record_failure() to the outer handler, so should_skip() stayed
    False and the 30s loop bounced the single radio every tick instead of
    honoring the 60/120/300s ladder."""
    import meeting_scribe.wifi as wifi_mod

    monkeypatch.setattr(wifi_mod, "_nmcli_ap_is_active", lambda **kw: False)  # AP stays down

    from meeting_scribe.net_daemon import reconciler

    async def _boom_boot():
        raise RuntimeError("ap activation timed out")

    monkeypatch.setattr(reconciler, "boot_reconcile", _boom_boot)

    summary = _run(reconciler.reconcile_once())
    assert "ap_restart" in summary["actions"]
    assert summary["ap"] == "recovering"
    # The raise armed the backoff, so the next tick skips the heal attempt.
    assert reconciler._ap_heal_backoff.should_skip() is True


def test_reconcile_once_re_ups_dropped_sta(stub_wifi, monkeypatch, fresh_settings) -> None:
    """Active profile set but STA not associated → wan_up fires."""

    async def _ap_channel():
        return 44

    async def _no_link():
        return None

    fake_wan_up = AsyncMock(return_value={"retune": None, "associated_bss": "aa:bb:cc:00:00:01"})

    import meeting_scribe.wifi as wifi_mod
    import meeting_scribe.wifi_wan as ww

    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)
    monkeypatch.setattr(wifi_mod, "_ms_fw_present", lambda: True)
    monkeypatch.setattr(ww, "_read_sta_link_info", _no_link)
    monkeypatch.setattr(ww, "wan_up", fake_wan_up)
    fresh_settings._save_settings_override(
        {"wan_active_profile_id": "12345678-1234-4567-8901-123456789abc"}
    )

    from meeting_scribe.net_daemon import reconciler

    summary = _run(reconciler.reconcile_once())
    assert "sta_up" in summary["actions"]
    # Co-channel-only: the reconcile path never moves the AP (retune_ap=False) and
    # scans ONLY the AP's channel (scan_channels=[ap_ch]) so it never sweeps the
    # radio off-channel; it aborts if a client appears (operator wan_up keeps the
    # defaults).
    fake_wan_up.assert_awaited_once_with(
        "12345678-1234-4567-8901-123456789abc",
        retune_ap=False,
        force_retune=False,
        abort_if_clients=True,
        scan_channels=[44],
    )


def test_reconcile_once_defers_sta_when_clients_connected(
    stub_wifi, monkeypatch, fresh_settings
) -> None:
    """AP clients connected -> never sweep the single radio for an STA scan."""

    async def _ap_channel():
        return 44

    async def _no_link():
        return None

    async def _two_clients():
        return 2

    fake_wan_up = AsyncMock()
    import meeting_scribe.wifi as wifi_mod
    import meeting_scribe.wifi_wan as ww

    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)
    monkeypatch.setattr(wifi_mod, "_ms_fw_present", lambda: True)
    monkeypatch.setattr(wifi_mod, "runtime_ap_station_count_or_unknown", _two_clients)
    monkeypatch.setattr(ww, "_read_sta_link_info", _no_link)
    monkeypatch.setattr(ww, "wan_up", fake_wan_up)
    fresh_settings._save_settings_override(
        {"wan_active_profile_id": "12345678-1234-4567-8901-123456789abc"}
    )

    from meeting_scribe.net_daemon import reconciler

    summary = _run(reconciler.reconcile_once())
    assert summary["sta"] == "deferred_clients"
    assert "sta_up" not in summary["actions"]
    fake_wan_up.assert_not_awaited()


def test_reconcile_once_defers_sta_when_client_count_unknown(
    stub_wifi, monkeypatch, fresh_settings
) -> None:
    """Station probe failed (unknown) -> fail-SAFE, treat as maybe-clients."""

    async def _ap_channel():
        return 44

    async def _no_link():
        return None

    async def _unknown():
        return None

    fake_wan_up = AsyncMock()
    import meeting_scribe.wifi as wifi_mod
    import meeting_scribe.wifi_wan as ww

    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)
    monkeypatch.setattr(wifi_mod, "_ms_fw_present", lambda: True)
    monkeypatch.setattr(wifi_mod, "runtime_ap_station_count_or_unknown", _unknown)
    monkeypatch.setattr(ww, "_read_sta_link_info", _no_link)
    monkeypatch.setattr(ww, "wan_up", fake_wan_up)
    fresh_settings._save_settings_override(
        {"wan_active_profile_id": "12345678-1234-4567-8901-123456789abc"}
    )

    from meeting_scribe.net_daemon import reconciler

    summary = _run(reconciler.reconcile_once())
    assert summary["sta"] == "deferred_unknown"
    fake_wan_up.assert_not_awaited()


def test_reconcile_once_backs_off_after_wan_up_failure(
    stub_wifi, monkeypatch, fresh_settings
) -> None:
    """A wan_up failure (uplink absent) backs off: the next tick is skipped
    until the cooldown elapses, then it retries."""

    async def _ap_channel():
        return 44

    async def _no_link():
        return None

    from meeting_scribe.wan_scan import WanUpError

    n = {"calls": 0}

    async def _failing_wan_up(profile_id, **kw):
        n["calls"] += 1
        raise WanUpError("ssid_not_visible")

    import meeting_scribe.wifi as wifi_mod
    import meeting_scribe.wifi_wan as ww

    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)
    monkeypatch.setattr(wifi_mod, "_ms_fw_present", lambda: True)
    monkeypatch.setattr(ww, "_read_sta_link_info", _no_link)
    monkeypatch.setattr(ww, "wan_up", _failing_wan_up)
    fresh_settings._save_settings_override(
        {"wan_active_profile_id": "12345678-1234-4567-8901-123456789abc"}
    )

    from meeting_scribe.net_daemon import reconciler

    clock = {"now": 1000.0}
    monkeypatch.setattr(reconciler, "_monotonic", lambda: clock["now"])

    s1 = _run(reconciler.reconcile_once())
    assert s1["sta"] == "wan_up_failed" and n["calls"] == 1
    s2 = _run(reconciler.reconcile_once())  # immediately -> backoff, no attempt
    assert s2["sta"] == "backoff" and n["calls"] == 1
    clock["now"] += 121.0  # past the 120s first-failure cooldown
    s3 = _run(reconciler.reconcile_once())
    assert s3["sta"] == "wan_up_failed" and n["calls"] == 2


def test_reconcile_once_profile_change_resets_backoff(
    stub_wifi, monkeypatch, fresh_settings
) -> None:
    """Switching the active WAN profile bypasses the prior profile's cooldown."""

    async def _ap_channel():
        return 44

    async def _no_link():
        return None

    from meeting_scribe.wan_scan import WanUpError

    n = {"calls": 0}

    async def _failing_wan_up(profile_id, **kw):
        n["calls"] += 1
        raise WanUpError("ssid_not_visible")

    import meeting_scribe.wifi as wifi_mod
    import meeting_scribe.wifi_wan as ww

    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)
    monkeypatch.setattr(wifi_mod, "_ms_fw_present", lambda: True)
    monkeypatch.setattr(ww, "_read_sta_link_info", _no_link)
    monkeypatch.setattr(ww, "wan_up", _failing_wan_up)

    from meeting_scribe.net_daemon import reconciler

    clock = {"now": 1000.0}
    monkeypatch.setattr(reconciler, "_monotonic", lambda: clock["now"])

    fresh_settings._save_settings_override(
        {"wan_active_profile_id": "11111111-1111-4111-8111-111111111111"}
    )
    s1 = _run(reconciler.reconcile_once())  # profile A fails -> backoff
    assert s1["sta"] == "wan_up_failed" and n["calls"] == 1
    s2 = _run(reconciler.reconcile_once())  # A still in cooldown
    assert s2["sta"] == "backoff" and n["calls"] == 1
    # Switch to profile B: tried immediately despite A's cooldown.
    fresh_settings._save_settings_override(
        {"wan_active_profile_id": "22222222-2222-4222-8222-222222222222"}
    )
    s3 = _run(reconciler.reconcile_once())
    assert s3["sta"] == "wan_up_failed" and n["calls"] == 2


def test_reconcile_once_skips_sta_up_when_wan_up_in_progress(
    stub_wifi, monkeypatch, fresh_settings
) -> None:
    """STA not associated but a wan_up is already running (operator hit
    the REST/CLI bring-up) → the reconciler SKIPS its own wan_up instead
    of overlapping it. Prevents the rc=4 'base network connection was
    interrupted' churn."""

    async def _ap_channel():
        return 44

    async def _no_link():
        return None

    fake_wan_up = AsyncMock()

    import meeting_scribe.wifi as wifi_mod
    import meeting_scribe.wifi_wan as ww

    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)
    monkeypatch.setattr(wifi_mod, "_ms_fw_present", lambda: True)
    monkeypatch.setattr(ww, "_read_sta_link_info", _no_link)
    monkeypatch.setattr(ww, "wan_up", fake_wan_up)
    # Simulate an in-flight wan_up from another caller.
    monkeypatch.setattr(ww, "wan_up_in_progress", lambda: True)
    fresh_settings._save_settings_override(
        {"wan_active_profile_id": "12345678-1234-4567-8901-123456789abc"}
    )

    from meeting_scribe.net_daemon import reconciler

    summary = _run(reconciler.reconcile_once())
    assert "sta_up" not in summary["actions"]
    assert summary["sta"] == "wan_up_in_progress"
    fake_wan_up.assert_not_awaited()


def test_reconcile_once_no_active_profile_no_action(stub_wifi, monkeypatch, fresh_settings) -> None:
    """No wan_active_profile_id → STA bring-up does NOT fire even
    when no link exists. Respects operator intent (they haven't
    chosen an upstream yet)."""

    async def _ap_channel():
        return 36

    async def _no_link():
        return None

    fake_wan_up = AsyncMock()

    import meeting_scribe.wifi as wifi_mod
    import meeting_scribe.wifi_wan as ww

    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)
    monkeypatch.setattr(wifi_mod, "_ms_fw_present", lambda: True)
    monkeypatch.setattr(ww, "_read_sta_link_info", _no_link)
    monkeypatch.setattr(ww, "wan_up", fake_wan_up)

    from meeting_scribe.net_daemon import reconciler

    summary = _run(reconciler.reconcile_once())
    assert "sta_up" not in summary["actions"]
    assert summary["sta"] == "no_active_profile"
    fake_wan_up.assert_not_awaited()


def test_reconcile_once_reapplies_wiped_firewall(
    stub_wifi, stub_sta_link_none, monkeypatch, fresh_settings
) -> None:
    """ms-fw rules missing while AP is up → reconcile_once re-applies
    the firewall (self-heal after a k3s/kube-proxy iptables rebuild)."""

    async def _ap_channel():
        return 44

    fake_reconcile = AsyncMock()

    import meeting_scribe.wifi as wifi_mod

    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)
    monkeypatch.setattr(wifi_mod, "_ms_fw_present", lambda: False)
    monkeypatch.setattr(wifi_mod, "reconcile_network_state", fake_reconcile)

    from meeting_scribe.net_daemon import reconciler

    summary = _run(reconciler.reconcile_once())
    assert "firewall_reapply" in summary["actions"]
    fake_reconcile.assert_awaited_once()


def test_reconcile_once_skips_firewall_reapply_when_ap_down(
    stub_wifi, stub_sta_link_none, monkeypatch, fresh_settings
) -> None:
    """AP down → boot_reconcile handles the firewall; the standalone
    presence-driven re-apply does NOT also fire (boot_reconcile already
    re-applied as part of bring-up)."""
    probe = {"calls": 0}

    def _ap_active(**kw):
        probe["calls"] += 1
        return probe["calls"] > 1  # down first, healed after boot_reconcile

    async def _ap_channel():
        return 44

    fake_reconcile = AsyncMock()

    import meeting_scribe.wifi as wifi_mod

    monkeypatch.setattr(wifi_mod, "_nmcli_ap_is_active", _ap_active)
    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)
    monkeypatch.setattr(wifi_mod, "_ms_fw_present", lambda: False)
    monkeypatch.setattr(wifi_mod, "reconcile_network_state", fake_reconcile)

    from meeting_scribe.net_daemon import reconciler

    summary = _run(reconciler.reconcile_once())
    assert "ap_restart" in summary["actions"]
    assert "firewall_reapply" not in summary["actions"]
    fake_reconcile.assert_not_awaited()


def test_reconcile_once_skips_when_uplink_off_channel(
    stub_wifi, monkeypatch, fresh_settings
) -> None:
    """Co-channel-only: an off-channel uplink => reconcile skips with
    no_cochannel_uplink (AP untouched), NOT a backoff failure."""
    import meeting_scribe.wifi as wifi_mod
    import meeting_scribe.wifi_wan as ww

    async def _ap_channel():
        return 44

    async def _no_link():
        return None

    async def _raise_off_channel(*a, **k):
        raise ww.WanUpError("uplink_not_co_channel", current_channel=44, target_channel=48)

    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)
    monkeypatch.setattr(wifi_mod, "_ms_fw_present", lambda: True)
    monkeypatch.setattr(ww, "_read_sta_link_info", _no_link)
    monkeypatch.setattr(ww, "wan_up", _raise_off_channel)
    fresh_settings._save_settings_override(
        {"wan_active_profile_id": "12345678-1234-4567-8901-123456789abc"}
    )

    from meeting_scribe.net_daemon import reconciler

    summary = _run(reconciler.reconcile_once())
    assert summary["sta"] == "no_cochannel_uplink"
    assert "sta_up" in summary["actions"]


def test_boot_reconcile_enforces_wired_metric(
    stub_wifi, stub_sta_link_none, fresh_settings, monkeypatch
) -> None:
    """boot_reconcile pins the wired LAN metric so the STA can never outrank it."""
    calls = []

    async def _spy():
        calls.append(True)
        return False

    import meeting_scribe.wifi_wan as ww

    monkeypatch.setattr(ww, "enforce_wired_preferred", _spy)
    from meeting_scribe.net_daemon.reconciler import boot_reconcile

    _run(boot_reconcile())
    assert calls, "boot_reconcile must enforce the wired metric"


def test_reconcile_once_enforces_wired_metric_every_tick(
    stub_wifi, fresh_settings, monkeypatch
) -> None:
    """Every tick pins the wired LAN (covers a wired cable that comes up AFTER the
    STA is already active); a metric change is surfaced in the action summary."""
    calls = []

    async def _spy():
        calls.append(True)
        return True  # simulate a drift-correcting metric change

    async def _ap_channel():
        return 44

    async def _no_link():
        return None

    import meeting_scribe.wifi as wifi_mod
    import meeting_scribe.wifi_wan as ww

    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)
    monkeypatch.setattr(wifi_mod, "_ms_fw_present", lambda: True)
    monkeypatch.setattr(ww, "_read_sta_link_info", _no_link)
    monkeypatch.setattr(ww, "enforce_wired_preferred", _spy)

    from meeting_scribe.net_daemon import reconciler

    summary = _run(reconciler.reconcile_once())
    assert calls, "reconcile_once must enforce the wired metric each tick"
    assert "wired_metric_pinned" in summary["actions"]


# ─── AP self-heal: authoritative liveness + intent-gate + backoff ──


def test_reconcile_once_detects_down_ap_despite_channel_fallback(
    stub_wifi, stub_sta_link_none, monkeypatch, fresh_settings
) -> None:
    """Split-brain regression: ``runtime_ap_channel`` returns the stored 36 for
    a DOWN AP (its down-fallback), which fooled the old ``is None`` gate. The
    authoritative ``_nmcli_ap_is_active`` probe must still see the outage and
    repair it."""
    probe = {"calls": 0}

    def _ap_active(**kw):
        probe["calls"] += 1
        return probe["calls"] > 1  # down, then healed

    async def _ap_channel():
        return 36  # the misleading stored-channel fallback

    import meeting_scribe.wifi as wifi_mod

    monkeypatch.setattr(wifi_mod, "_nmcli_ap_is_active", _ap_active)
    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)

    from meeting_scribe.net_daemon import reconciler

    summary = _run(reconciler.reconcile_once())
    assert "ap_restart" in summary["actions"]
    assert len(stub_wifi["wifi_up"]) >= 1
    assert summary["ap"] == "ch=36"


def test_reconcile_once_off_mode_reports_off_no_heal(
    stub_wifi, stub_sta_link_none, monkeypatch, fresh_settings
) -> None:
    """AP down but ``wifi_mode=off`` (operator intent) → report ``off``, never
    heal, and reset the heal backoff."""
    import meeting_scribe.wifi as wifi_mod

    monkeypatch.setattr(wifi_mod, "_nmcli_ap_is_active", lambda **kw: False)
    fresh_settings._save_settings_override({"wifi_mode": "off"})

    from meeting_scribe.net_daemon import reconciler

    reconciler._ap_heal_backoff.record_failure()  # pretend a prior failure
    summary = _run(reconciler.reconcile_once())
    assert summary["ap"] == "off"
    assert "ap_restart" not in summary["actions"]
    assert stub_wifi["wifi_up"] == []
    assert not reconciler._ap_heal_backoff.should_skip()  # reset


def test_reconcile_once_splat_ceded_no_heal(
    stub_wifi, stub_sta_link_none, monkeypatch, fresh_settings
) -> None:
    """AP down because splatfarm owns the shared radio → report ``ceded``, never
    heal (bringing the AP up would steal the radio mid-capture)."""
    import meeting_scribe.radio_claim as rc
    import meeting_scribe.wifi as wifi_mod

    monkeypatch.setattr(wifi_mod, "_nmcli_ap_is_active", lambda **kw: False)
    monkeypatch.setattr(rc, "splat_owns_radio", lambda: True)

    from meeting_scribe.net_daemon import reconciler

    summary = _run(reconciler.reconcile_once())
    assert summary["ap"] == "ceded"
    assert "ap_restart" not in summary["actions"]
    assert stub_wifi["wifi_up"] == []


def test_reconcile_once_classifies_off_limits_sta(stub_wifi, monkeypatch, fresh_settings) -> None:
    """AP down + live STA on 6 GHz ch 1 (5955 MHz) → classify ``sta_off_limits``
    and back off, NOT a doomed bring-up. Guards the 5955->ch1 trap: channel 1
    alone would read as an allowed 2.4 GHz channel."""
    import meeting_scribe.wifi as wifi_mod
    import meeting_scribe.wifi_wan as ww

    async def _link_6ghz():
        return {"channel": 1, "freq_mhz": 5955, "bssid": "aa:bb:cc:00:00:06"}

    monkeypatch.setattr(wifi_mod, "_nmcli_ap_is_active", lambda **kw: False)
    monkeypatch.setattr(ww, "_read_sta_link_info", _link_6ghz)

    from meeting_scribe.net_daemon import reconciler

    summary = _run(reconciler.reconcile_once())
    assert summary["ap"] == "sta_off_limits"
    assert "ap_restart" not in summary["actions"]
    assert stub_wifi["wifi_up"] == []


def test_boot_reconcile_aligns_to_stored_profile_channel_when_sta_absent(
    stub_wifi, stub_sta_link_none, fresh_settings, monkeypatch
) -> None:
    """STA not associated yet (boot race) → align the AP to the active WAN
    profile's stored channel so the first bring-up already targets ch 40, not
    the stale stored 36."""
    monkeypatch.setattr(fresh_settings, "_effective_wan_active_profile_id", lambda: "id-A")
    monkeypatch.setattr(fresh_settings, "_find_wan_profile_by_id", lambda pid: {"channel": 40})

    from meeting_scribe.net_daemon.reconciler import boot_reconcile

    _run(boot_reconcile())
    cfg = stub_wifi["wifi_up"][0]
    assert cfg.channel == 40
    assert cfg.band == "a"


def test_boot_reconcile_does_not_align_to_stored_dfs_channel(
    stub_wifi, stub_sta_link_none, fresh_settings, monkeypatch
) -> None:
    """A stored profile channel that is DFS (100) must NOT be adopted by the AP;
    the operator channel stands."""
    monkeypatch.setattr(fresh_settings, "_effective_wan_active_profile_id", lambda: "id-A")
    monkeypatch.setattr(fresh_settings, "_find_wan_profile_by_id", lambda pid: {"channel": 100})

    from meeting_scribe.net_daemon.reconciler import boot_reconcile

    _run(boot_reconcile())
    assert stub_wifi["wifi_up"][0].channel == 36


def test_boot_reconcile_does_not_align_live_sta_on_6ghz(
    stub_wifi, fresh_settings, monkeypatch
) -> None:
    """A live STA on 6 GHz ch 1 (5955 MHz) must NOT drag the AP to 2.4 GHz ch 1;
    frequency, not channel, classifies it as off-limits."""
    import meeting_scribe.wifi_wan as ww

    async def _link_6ghz():
        return {"channel": 1, "freq_mhz": 5955, "bssid": "aa:bb:cc:00:00:06"}

    monkeypatch.setattr(ww, "_read_sta_link_info", _link_6ghz)

    from meeting_scribe.net_daemon.reconciler import boot_reconcile

    _run(boot_reconcile())
    assert stub_wifi["wifi_up"][0].channel == 36


def test_boot_reconcile_no_active_profile_keeps_operator_channel(
    stub_wifi, stub_sta_link_none, fresh_settings, monkeypatch
) -> None:
    """No live STA and no active WAN profile → the operator-stored channel
    stands (nothing to align to)."""
    monkeypatch.setattr(fresh_settings, "_effective_wan_active_profile_id", lambda: None)

    from meeting_scribe.net_daemon.reconciler import boot_reconcile

    _run(boot_reconcile())
    assert stub_wifi["wifi_up"][0].channel == 36


def test_ap_heal_backoff_ladder(monkeypatch) -> None:
    """First attempt immediate; consecutive failures escalate 60->120s; success
    resets."""
    from meeting_scribe.net_daemon import reconciler

    clock = {"now": 1000.0}
    monkeypatch.setattr(reconciler, "_monotonic", lambda: clock["now"])
    b = reconciler._ApHealBackoff()

    assert not b.should_skip()  # first attempt runs immediately
    b.record_failure()
    assert b.should_skip()  # inside 60s
    clock["now"] += 61.0
    assert not b.should_skip()
    b.record_failure()  # second failure -> 120s
    clock["now"] += 61.0
    assert b.should_skip()
    clock["now"] += 60.0
    assert not b.should_skip()
    b.record_success()
    assert not b.should_skip()


def test_reconcile_once_ap_heal_backs_off_after_failed_recovery(
    stub_wifi, stub_sta_link_none, monkeypatch, fresh_settings
) -> None:
    """A recovery that does not bring the AP up backs off: the next tick is
    skipped (heal_backoff) until the cooldown elapses, then it retries. No hot
    45s-bring-up loop every 30s."""
    import meeting_scribe.wifi as wifi_mod

    monkeypatch.setattr(wifi_mod, "_nmcli_ap_is_active", lambda **kw: False)  # heal never sticks

    async def _ap_channel():
        return 36

    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)

    from meeting_scribe.net_daemon import reconciler

    clock = {"now": 1000.0}
    monkeypatch.setattr(reconciler, "_monotonic", lambda: clock["now"])

    s1 = _run(reconciler.reconcile_once())
    assert "ap_restart" in s1["actions"] and s1["ap"] == "recovering"
    assert len(stub_wifi["wifi_up"]) == 1

    s2 = _run(reconciler.reconcile_once())  # inside cooldown -> skip
    assert "ap_restart" not in s2["actions"] and s2["ap"] == "heal_backoff"
    assert len(stub_wifi["wifi_up"]) == 1

    clock["now"] += 61.0  # past the 60s first-failure cooldown
    s3 = _run(reconciler.reconcile_once())
    assert "ap_restart" in s3["actions"]
    assert len(stub_wifi["wifi_up"]) == 2
