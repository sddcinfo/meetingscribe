"""wifi_coord.retune_ap_to - AP retune coordinator.

Pins the three architectural guarantees:

1. **Guest-count gate** - refuses to bounce the AP with ``reason=
   guests_connected`` when associated stations would be dropped
   (unless ``force=True``).
2. **Full band+channel passthrough** - calls ``wifi.build_config`` with
   BOTH band and channel from the target. Regression guard against the
   Codex iter-3 P1 trap where ``build_config``'s ``band="a"`` default
   would silently produce an invalid 5 GHz config for a 2.4 GHz target.
3. **No-op short-circuit** - when the AP is already on the target
   channel, returns ``skipped=True reason=already_on_target`` without
   touching the radio.
4. **DFS refusal** - a target on a radar-protected channel (52-144)
   refuses the move unconditionally (``reason=dfs_refused``) without any
   teardown. Moving there blacks the AP out for a full CAC window, so DFS
   is never a valid target (there is no override).

The tests stub ``wifi.runtime_ap_channel`` / ``runtime_ap_station_count``
/ ``build_config`` / ``wifi_up`` so the suite runs without nmcli/iw
shellouts.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from meeting_scribe import wifi_coord
from meeting_scribe.wifi_wan import TargetBss


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _target(channel: int, band: str | None = None) -> TargetBss:
    return TargetBss(
        ssid="TestSSID",
        bssid="aa:bb:cc:dd:ee:ff",
        band=band or ("a" if channel >= 36 else "bg"),
        channel=channel,
        signal_dbm=-50.0,
    )


@pytest.fixture
def stub_wifi(monkeypatch):
    """Stub all the ``wifi`` module surfaces ``wifi_coord`` consults.

    Stubs ``wifi_switch`` (the rollback-capable primitive
    ``retune_ap_to`` actually calls), not ``wifi_up`` - the former is
    the AP-safety guarantee. Tests assert calls land on
    ``wifi_switch`` so a future regression that reverts to ``wifi_up``
    breaks loudly here.
    """
    calls: dict[str, list] = {"build_config": [], "wifi_switch": []}
    state = {"channel": 36, "stations": 0}

    async def _ap_channel():
        return state["channel"]

    async def _station_count():
        return state["stations"] or 0

    async def _station_count_or_unknown():
        # ``None`` models a probe failure (unknown); tests set state["stations"]
        # to None to exercise the fail-safe retune guard.
        return state["stations"]

    def _build_config(**kwargs):
        calls["build_config"].append(kwargs)
        return ("FAKE_CFG", kwargs)

    async def _wifi_switch(cfg):
        calls["wifi_switch"].append(cfg)
        # Simulate the AP being on the new channel after bring-up.
        state["channel"] = cfg[1]["channel"]
        # And clients drop during the bounce.
        state["stations"] = 0

    import meeting_scribe.wifi as wifi_mod

    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_channel)
    monkeypatch.setattr(wifi_mod, "runtime_ap_station_count", _station_count)
    monkeypatch.setattr(wifi_mod, "runtime_ap_station_count_or_unknown", _station_count_or_unknown)
    monkeypatch.setattr(wifi_mod, "build_config", _build_config)
    monkeypatch.setattr(wifi_mod, "wifi_switch", _wifi_switch)
    return calls, state


# ─── happy path ───────────────────────────────────────────────


def test_retune_applies_when_no_clients(stub_wifi) -> None:
    _calls, state = stub_wifi
    state["channel"] = 36
    state["stations"] = 0
    result = _run(wifi_coord.retune_ap_to(_target(44)))
    assert result.applied is True
    assert result.skipped is False
    assert result.reason is None
    assert result.target_channel == 44
    assert result.current_channel == 36


def test_retune_passes_both_band_and_channel_to_build_config(stub_wifi) -> None:
    """Codex iter-3 P1 regression: ``build_config(band="a")`` is the
    silent default. A 2.4 GHz target MUST pass ``band="bg"`` explicitly,
    or the AP gets configured with the wrong band.
    """
    calls, _ = stub_wifi
    _run(wifi_coord.retune_ap_to(_target(channel=11, band="bg")))
    assert len(calls["build_config"]) == 1
    kw = calls["build_config"][0]
    assert kw["band"] == "bg"
    assert kw["channel"] == 11
    assert kw["mode"] == "admin"


def test_retune_passes_5ghz_band_explicitly(stub_wifi) -> None:
    """Counterpart of the 2.4 GHz test - even when the band happens to
    match the default, we pass it explicitly so the contract is the
    same on both paths."""
    calls, _ = stub_wifi
    _run(wifi_coord.retune_ap_to(_target(channel=44, band="a")))
    kw = calls["build_config"][0]
    assert kw["band"] == "a"
    assert kw["channel"] == 44


# ─── guest gate ────────────────────────────────────────────────


def test_retune_refuses_with_guests_connected(stub_wifi) -> None:
    calls, state = stub_wifi
    state["channel"] = 36
    state["stations"] = 3  # someone's on the AP
    result = _run(wifi_coord.retune_ap_to(_target(44)))
    assert result.applied is False
    assert result.skipped is True
    assert result.reason == "guests_connected"
    assert result.clients == 3
    assert result.target_channel == 44
    assert result.current_channel == 36
    # Did NOT touch the radio.
    assert calls["build_config"] == []
    assert calls["wifi_switch"] == []


def test_retune_refuses_when_client_count_unknown(stub_wifi) -> None:
    """Fail-SAFE: a probe failure (unknown count) must NOT bounce the AP on a
    non-forced retune (a client could be connected)."""
    calls, state = stub_wifi
    state["channel"] = 36
    state["stations"] = None  # iw dump failed -> unknown
    result = _run(wifi_coord.retune_ap_to(_target(44)))
    assert result.applied is False
    assert result.skipped is True
    assert result.reason == "client_count_unknown"
    assert calls["wifi_switch"] == []  # radio NOT bounced


def test_retune_force_bounces_guests(stub_wifi) -> None:
    calls, state = stub_wifi
    state["channel"] = 36
    state["stations"] = 5
    result = _run(wifi_coord.retune_ap_to(_target(44), force=True))
    assert result.applied is True
    assert result.skipped is False
    assert len(calls["wifi_switch"]) == 1


# ─── no-op short-circuit ───────────────────────────────────────


def test_retune_already_on_target_short_circuits(stub_wifi) -> None:
    calls, state = stub_wifi
    state["channel"] = 44
    state["stations"] = 2  # has guests, but they DON'T get bounced
    result = _run(wifi_coord.retune_ap_to(_target(44)))
    assert result.applied is False
    assert result.skipped is True
    assert result.reason == "already_on_target"
    # Did NOT touch the radio.
    assert calls["build_config"] == []
    assert calls["wifi_switch"] == []


# ─── DFS refusal (default) ─────────────────────────────────────


def test_retune_refuses_dfs_move_by_default(stub_wifi) -> None:
    """A DFS target refuses the move WITHOUT touching the radio.

    Moving the serving AP onto a radar-protected channel (52-144) forces
    a 60-120 s CAC blackout of the appliance's primary function - and the
    move can time out entirely. By default we keep the AP on its current
    channel and return ``reason="dfs_refused"`` so no teardown happens.
    """
    calls, state = stub_wifi
    state["channel"] = 36
    state["stations"] = 0
    result = _run(wifi_coord.retune_ap_to(_target(60, band="a")))
    assert result.applied is False
    assert result.skipped is True
    assert result.reason == "dfs_refused"
    assert result.is_dfs is True
    assert result.current_channel == 36
    assert result.target_channel == 60
    # Crucially: the radio was NEVER torn down.
    assert calls["build_config"] == []
    assert calls["wifi_switch"] == []


def test_retune_dfs_refused_even_with_force(stub_wifi) -> None:
    """DFS has no override. ``force`` only governs bouncing connected guests,
    so even ``force=True`` still refuses a DFS move and never touches the radio."""
    calls, state = stub_wifi
    state["channel"] = 36
    state["stations"] = 0
    result = _run(wifi_coord.retune_ap_to(_target(60, band="a"), force=True))
    assert result.applied is False
    assert result.skipped is True
    assert result.reason == "dfs_refused"
    assert result.target_channel == 60
    assert calls["build_config"] == []
    assert calls["wifi_switch"] == []


def test_retune_non_dfs_keeps_is_dfs_false(stub_wifi) -> None:
    _calls, state = stub_wifi
    state["channel"] = 36
    state["stations"] = 0
    result = _run(wifi_coord.retune_ap_to(_target(44, band="a")))
    assert result.applied is True
    assert result.is_dfs is False


def test_retune_dfs_refusal_takes_precedence_over_guests(stub_wifi) -> None:
    """DFS is a harder blocker than a guest bounce: even with clients
    attached, a DFS target refuses as ``dfs_refused`` (the move is
    impossible without a blackout regardless of ``force``), not
    ``guests_connected``. The radio stays untouched either way.
    """
    calls, state = stub_wifi
    state["channel"] = 36
    state["stations"] = 3
    result = _run(wifi_coord.retune_ap_to(_target(60, band="a")))
    assert result.skipped is True
    assert result.reason == "dfs_refused"
    assert result.is_dfs is True
    assert calls["wifi_switch"] == []
