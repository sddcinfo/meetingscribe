"""wifi_wan orchestrator suite - status/probe/portal, scan/consolidate,
band selection, prefer-STA (part 2 of 2). Fixtures live in this dir's
conftest.py; shared helpers in _helpers.py. Split from the former
tests/test_wifi_wan.py to stay under the size ceiling."""

from __future__ import annotations

import asyncio

import pytest
from _helpers import _VALID_UUID, _VALID_UUID_2, _build_profile, _run

import meeting_scribe.wifi_wan as wifi_wan
from meeting_scribe.server_support import secrets

# ─── wan_status: per-iface independence (P1 captive-mask fix) ──


@pytest.mark.real_gb10  # exercises the host's real per-iface connectivity probe; not hermetic
def test_status_per_iface_connectivity(
    fresh_settings, fake_runner, stub_reconcile, monkeypatch
) -> None:
    """Wired-full + wlan_sta-portal must be reported correctly per-iface."""
    fake_runner.respond_prefix(
        ["ip", "-br", "link", "show", "enP7s7"],
        stdout="enP7s7           UP             4c:c5:d9:bd:f4:26\n",
    )
    fake_runner.respond_prefix(
        ["ip", "-br", "link", "show", "wlan_sta"],
        stdout="wlan_sta         UP             50:bb:b5:50:ba:62\n",
    )
    fake_runner.respond_prefix(
        ["ip", "-4", "-br", "addr", "show", "enP7s7"],
        stdout="enP7s7           UP             192.0.2.50/24\n",
    )
    fake_runner.respond_prefix(
        ["ip", "-4", "-br", "addr", "show", "wlan_sta"],
        stdout="wlan_sta         UP             10.0.0.42/24\n",
    )
    fake_runner.respond_prefix(
        ["nmcli", "-t", "-f", "NAME,DEVICE", "con", "show", "--active"],
        stdout="Wired connection 3:enP7s7\nmeeting-scribe-sta-12345678-1234-4567-8901-123456789abc:wlan_sta\n",
    )
    fake_runner.respond_prefix(
        ["nmcli", "-t", "-f", "ipv4.route-metric", "con", "show", "Wired connection 3"],
        stdout="ipv4.route-metric:100\n",
    )
    fake_runner.respond_prefix(
        [
            "nmcli",
            "-t",
            "-f",
            "ipv4.route-metric",
            "con",
            "show",
            "meeting-scribe-sta-12345678-1234-4567-8901-123456789abc",
        ],
        stdout="ipv4.route-metric:600\n",
    )
    fake_runner.respond_prefix(
        ["ip", "-4", "route", "show", "default"],
        stdout=(
            "default via 192.0.2.1 dev enP7s7 proto dhcp metric 100\n"
            "default via 10.0.0.1 dev wlan_sta proto dhcp metric 600\n"
        ),
    )
    fake_runner.respond_prefix(
        ["nmcli", "-t", "-f", "IP4.CAPTIVE-PORTAL", "dev", "show", "wlan_sta"],
        stdout="IP4.CAPTIVE-PORTAL:https://venue.example/login\n",
    )
    fake_runner.respond_prefix(
        ["iw", "dev", "wlan_sta", "link"],
        stdout=(
            "Connected to aa:bb:cc:dd:ee:ff (on wlan_sta)\n\tSSID: TestSSID\n\tsignal: -55 dBm\n"
        ),
    )
    # Curl probe returns a 30x to the portal - per-iface captive.
    fake_runner.respond_prefix(
        ["curl", "--interface", "wlan_sta"],
        stdout="\n302\nhttps://venue.example/login\n",
    )

    # Simulate post-`wan up` state.
    fresh_settings._save_wan_profile(_build_profile())
    fresh_settings._set_wan_active_profile_id(_VALID_UUID)
    # And settings has the active set so wifi.profile_name resolves.
    fake_runner.nm_connections.add("meeting-scribe-sta-12345678-1234-4567-8901-123456789abc")

    monkeypatch.setattr(
        wifi_wan.Path,
        "exists",
        lambda self: str(self) == "/sys/class/net/wlan_sta" or True,
    )
    status = _run(wifi_wan.wan_status())

    assert status["wired"]["up"] is True
    assert status["wired"]["lease"] == "192.0.2.50"
    assert status["wired"]["default_route"] is True

    assert status["wifi"]["up"] is True
    assert status["wifi"]["lease"] == "10.0.0.42"
    # Per-iface captive - wired being full must NOT mask wlan_sta portal.
    assert status["wifi"]["connectivity"] == "portal"
    assert status["wifi"]["portal_url"] == "https://venue.example/login"
    assert status["wifi"]["default_route"] is False

    assert status["active_default"] == "enP7s7"


def test_captive_portal_url_parsed_from_nmcli_dev_show(fake_runner) -> None:
    """Always read CAPPORT via per-device ``IP4.CAPTIVE-PORTAL``."""
    fake_runner.respond_prefix(
        ["ip", "-br", "link", "show", "wlan_sta"],
        stdout="wlan_sta UP\n",
    )
    fake_runner.respond_prefix(
        ["nmcli", "-t", "-f", "IP4.CAPTIVE-PORTAL", "dev", "show", "wlan_sta"],
        stdout="IP4.CAPTIVE-PORTAL:https://capport.example/portal\n",
    )
    fake_runner.respond_prefix(
        ["curl", "--interface", "wlan_sta"],
        stdout="NetworkManager is online\n200\n\n",
    )
    conn, url = _run(wifi_wan.probe_wlan_sta_connectivity())
    # 200 + expected body wins regardless of CAPPORT URL.
    assert conn == "full"
    assert url is None


def test_probe_returns_full_for_200_with_expected_body(fake_runner) -> None:
    fake_runner.respond_prefix(
        ["ip", "-br", "link", "show", "wlan_sta"],
        stdout="wlan_sta UP\n",
    )
    fake_runner.respond_prefix(
        ["nmcli", "-t", "-f", "IP4.CAPTIVE-PORTAL", "dev", "show", "wlan_sta"],
        stdout="IP4.CAPTIVE-PORTAL:--\n",
    )
    fake_runner.respond_prefix(
        ["curl", "--interface", "wlan_sta"],
        stdout="NetworkManager is online\n\n200\n\n",
    )
    conn, url = _run(wifi_wan.probe_wlan_sta_connectivity())
    assert conn == "full"
    assert url is None


def test_probe_returns_none_when_link_down(fake_runner) -> None:
    fake_runner.respond_prefix(
        ["ip", "-br", "link", "show", "wlan_sta"],
        stdout="wlan_sta DOWN\n",
    )
    conn, url = _run(wifi_wan.probe_wlan_sta_connectivity())
    assert conn == "none"
    assert url is None


# ─── nmcli-based scan ──────────────────────────────────────────


def test_nmcli_terse_split_handles_escaped_colons() -> None:
    """``nmcli -t`` escapes colons inside fields with ``\\:`` - the parser
    must reassemble BSSIDs (which contain colons) correctly."""
    line = r"DellEfficiency_Guest:CC\:DB\:93\:C0\:4F\:A1:89:1:"
    fields = wifi_wan._split_nmcli_terse(line)
    assert fields == ["DellEfficiency_Guest", "CC:DB:93:C0:4F:A1", "89", "1", ""]


def test_parse_nmcli_wifi_list_yields_scan_entries() -> None:
    # Terse fields: SSID:BSSID:SIGNAL:FREQ:CHAN:SECURITY (FREQ carries the band).
    sample = (
        "DellEfficiency_Guest:CC\\:DB\\:93\\:C0\\:4F\\:A1:89:2412 MHz:1:\n"
        "DellEfficiency_Corp:CC\\:DB\\:93\\:C0\\:7C\\:8F:57:5180 MHz:36:WPA2 802.1X\n"
        ":FF\\:FF\\:FF\\:FF\\:FF\\:FF:10:2412 MHz:1:\n"
    )
    entries = wifi_wan._parse_nmcli_wifi_list(sample)
    assert len(entries) == 2
    guest = entries[0]
    assert guest.ssid == "DellEfficiency_Guest"
    assert guest.bssid == "cc:db:93:c0:4f:a1"
    assert guest.channel == 1
    assert guest.freq_mhz == 2412
    assert guest.security == "open"
    corp = entries[1]
    assert corp.ssid == "DellEfficiency_Corp"
    assert corp.channel == 36
    assert corp.freq_mhz == 5180
    # ``WPA2 802.1X`` → wpa-eap (Enterprise - 802.1X wins precedence
    # over the PSK family tokens).
    assert corp.security == "wpa-eap"


def test_parse_nmcli_signal_percent_inverts_nm_curve() -> None:
    """NM computes SIGNAL as pct = (dbm + 100) * 100 / 60 (dbm clamped to
    [-100, -40]); the parser must invert exactly that. 50% is -70 dBm,
    NOT -75: the old 0.5 slope under-reported by up to 10 dB, which made
    the -75 usable-signal floor behave like -70 and rejected every
    mid-strength BSS with ``uplink_too_weak``."""
    from meeting_scribe.wan_scan import WAN_MIN_SIGNAL_DBM

    sample = (
        "Guest:AA\\:BB\\:CC\\:DD\\:EE\\:01:50:2437 MHz:6:\n"
        "Guest:AA\\:BB\\:CC\\:DD\\:EE\\:02:100:2437 MHz:6:\n"
        "Guest:AA\\:BB\\:CC\\:DD\\:EE\\:03:0:2437 MHz:6:\n"
    )
    mid, best, worst = wifi_wan._parse_nmcli_wifi_list(sample)
    assert mid.signal_dbm == pytest.approx(-70.0)
    assert best.signal_dbm == pytest.approx(-40.0)
    assert worst.signal_dbm == pytest.approx(-100.0)
    # The regression this guards: a 50% BSS sits ABOVE the -75 floor.
    assert mid.signal_dbm >= WAN_MIN_SIGNAL_DBM


def test_scan_upstream_uses_wlp9s9_when_sta_iface_missing(monkeypatch, fake_runner) -> None:
    """When ``wlan_sta`` doesn't exist, scan against the AP iface (wlP9s9).

    No ``stub_sta_iface_ensure`` in this test's fixtures, so the
    autouse Phase 3 preflight stub skips itself - ``scan_upstream``
    runs against the real ``FakeRunner`` ``nmcli dev wifi list``
    response staged below.
    """
    monkeypatch.setattr(
        "meeting_scribe.wifi_wan.Path",
        type(
            "FakePath",
            (),
            {
                "__init__": lambda self, p: setattr(self, "_p", p),
                "exists": lambda self: not str(self._p).endswith("/wlan_sta"),
            },
        ),
    )
    fake_runner.respond_prefix(
        [
            "nmcli",
            "-t",
            "-f",
            "SSID,BSSID,SIGNAL,FREQ,CHAN,SECURITY",
            "dev",
            "wifi",
            "list",
            "ifname",
            "wlP9s9",
        ],
        stdout="DellEfficiency_Guest:AA\\:BB\\:CC\\:DD\\:EE\\:FF:80:5180 MHz:36:\n",
    )
    entries = _run(wifi_wan.scan_upstream())
    assert len(entries) == 1
    assert entries[0].ssid == "DellEfficiency_Guest"
    list_call = next(c for c in fake_runner.calls if "list" in c and "ifname" in c)
    assert list_call[list_call.index("ifname") + 1] == "wlP9s9"


# ─── multi-BSSID profile disambiguation ──────────────────────


def test_profile_id_disambiguates_dup_ssid(fresh_settings) -> None:
    """Two profiles can share an SSID but differ in BSSID; CLI/REST
    resolves by uuid4 id, never SSID alone.
    """
    fresh_settings._save_wan_profile(_build_profile(_VALID_UUID))
    fresh_settings._save_wan_profile(_build_profile(_VALID_UUID_2, bssid="aa:bb:cc:dd:ee:ff"))
    by_ssid = fresh_settings._find_wan_profiles_by_ssid("TestSSID")
    assert {p["id"] for p in by_ssid} == {_VALID_UUID, _VALID_UUID_2}
    # Lookup by id is unambiguous.
    assert fresh_settings._find_wan_profile_by_id(_VALID_UUID)["bssid"] is None
    assert fresh_settings._find_wan_profile_by_id(_VALID_UUID_2)["bssid"] == "aa:bb:cc:dd:ee:ff"


# ─── Band classification + scan consolidation ─────────────────


def test_channel_to_band_24ghz() -> None:
    for ch in (1, 6, 11, 13, 14):
        assert wifi_wan.channel_to_band(ch) == "bg"


def test_channel_to_band_5ghz() -> None:
    for ch in (36, 64, 100, 149, 165):
        assert wifi_wan.channel_to_band(ch) == "a"


def test_consolidate_scan_groups_by_ssid_and_security() -> None:
    from meeting_scribe.wifi_sta import ScanEntry

    entries = [
        ScanEntry(
            bssid="aa:00:00:00:00:01", ssid="Foo", channel=36, signal_dbm=-50.0, security="wpa2-psk"
        ),
        ScanEntry(
            bssid="aa:00:00:00:00:02", ssid="Foo", channel=1, signal_dbm=-72.0, security="wpa2-psk"
        ),
        ScanEntry(
            bssid="aa:00:00:00:00:03",
            ssid="Foo",
            channel=149,
            signal_dbm=-65.0,
            security="wpa2-psk",
        ),
        # Same SSID but OPEN - treated as a separate network.
        ScanEntry(
            bssid="bb:00:00:00:00:01", ssid="Foo", channel=6, signal_dbm=-80.0, security="open"
        ),
        ScanEntry(
            bssid="cc:00:00:00:00:01", ssid="Bar", channel=6, signal_dbm=-40.0, security="wpa2-psk"
        ),
    ]
    groups = wifi_wan.consolidate_scan(entries)
    by_key = {(g.ssid, g.security): g for g in groups}

    foo_secure = by_key[("Foo", "wpa2-psk")]
    assert foo_secure.ap_count == 3
    assert foo_secure.bands == ("a", "bg")  # sorted; both bands present
    assert foo_secure.best_signal_dbm == -50.0
    assert foo_secure.best_signal_band == "a"  # the -50 BSS is on channel 36
    assert foo_secure.channels == (1, 36, 149)

    foo_open = by_key[("Foo", "open")]
    assert foo_open.ap_count == 1
    assert foo_open.bands == ("bg",)

    # Output is sorted by best signal descending - Bar (-40) > Foo-secure (-50).
    assert groups[0].ssid == "Bar"


def test_consolidate_scan_drops_empty_ssid() -> None:
    from meeting_scribe.wifi_sta import ScanEntry

    entries = [
        ScanEntry(
            bssid="aa:00:00:00:00:01", ssid="", channel=6, signal_dbm=-60.0, security="wpa2-psk"
        ),
        ScanEntry(
            bssid="aa:00:00:00:00:02", ssid="Real", channel=6, signal_dbm=-60.0, security="wpa2-psk"
        ),
    ]
    groups = wifi_wan.consolidate_scan(entries)
    assert [g.ssid for g in groups] == ["Real"]


# ─── Band wiring into NM profile add/modify ───────────────────


def test_wan_up_with_5ghz_band_sets_wifi_band_a(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    fresh_settings._save_wan_profile(_build_profile(band="a"))
    _run(wifi_wan.wan_up(_VALID_UUID))
    add = next(c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "add"])
    assert "wifi.band" in add
    assert add[add.index("wifi.band") + 1] == "a"


def test_wan_up_with_2ghz_band_sets_wifi_band_bg(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    fresh_settings._save_wan_profile(_build_profile(band="bg"))
    _run(wifi_wan.wan_up(_VALID_UUID))
    add = next(c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "add"])
    assert "wifi.band" in add
    assert add[add.index("wifi.band") + 1] == "bg"


def test_wan_up_with_auto_band_omits_wifi_band(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    fresh_settings._save_wan_profile(_build_profile(band="auto"))
    _run(wifi_wan.wan_up(_VALID_UUID))
    add = next(c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "add"])
    assert "wifi.band" not in add


def test_wan_up_preserved_profile_clears_wifi_band_on_auto(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    """Switching a preserved profile from a fixed band back to auto must
    emit ``-wifi.band ""`` so NM clears any prior pin. Drift class is
    ``benign`` (security identity unchanged, only the band differs), so
    the benign modify path runs - never touching ``wifi-sec.*``."""
    fresh_settings._save_wan_profile(_build_profile(band="auto"))
    name = f"meeting-scribe-sta-{_VALID_UUID}"
    fake_runner.nm_connections.add(name)
    # Stage a live profile whose security identity matches desired
    # (same psk_ref + hash), but with the band pinned to 5 GHz so the
    # diff returns ``benign``.
    expected_hash = wifi_wan._psk_hash("plaintext-for-UPSTREAM_WIFI_PSK", _VALID_UUID)
    fake_runner.stage_live_profile(
        name,
        key_mgmt="wpa-psk",
        ssid="TestSSID",
        bssid="",
        band="a",
        user_data=f"meeting-scribe.psk-ref = UPSTREAM_WIFI_PSK, "
        f"meeting-scribe.psk-hash = {expected_hash}",
    )
    fresh_settings._set_wan_active_profile_id(_VALID_UUID)
    _run(wifi_wan.wan_up(_VALID_UUID))
    mod = next(c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "modify"])
    assert "-wifi.band" in mod
    # The benign-modify path is the ONLY post-drift path that may not
    # touch wifi-sec.*. Hard-stop the regression.
    for tok in mod:
        assert not tok.startswith("wifi-sec."), (
            f"benign modify path must never emit wifi-sec.* args (saw {tok!r})"
        )


# ─── Open-network support ──────────────────────────────────────


def test_wan_up_open_network_omits_wifi_sec(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    """OPEN profile must NOT pass wifi-sec.* to nmcli con add."""
    fresh_settings._save_wan_profile(_build_profile(ssid="DellEfficiency_Guest", psk_ref=None))
    _run(wifi_wan.wan_up(_VALID_UUID))
    add = next(c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "add"])
    assert "wifi-sec.key-mgmt" not in add
    assert "wifi-sec.psk" not in add


def test_wan_up_open_network_skips_psk_resolver(
    fresh_settings, fake_runner, stub_sta_iface_ensure, stub_reconcile, monkeypatch
) -> None:
    """resolve_psk MUST NOT be called for an OPEN profile."""
    called = {"count": 0}

    def _spy(psk_ref):
        called["count"] += 1
        raise AssertionError(f"resolve_psk called for OPEN profile (ref={psk_ref!r})")

    monkeypatch.setattr(secrets, "resolve_psk", _spy)
    fresh_settings._save_wan_profile(_build_profile(ssid="DellEfficiency_Guest", psk_ref=None))
    _run(wifi_wan.wan_up(_VALID_UUID))
    assert called["count"] == 0


def test_wan_up_open_preserved_profile_no_wep_sentinel(
    fresh_settings, fake_runner, stub_sta_iface_ensure, stub_reconcile, monkeypatch
) -> None:
    """Inversion of the old "clears wifi-sec" test, which used to assert
    that the modify path emitted ``wifi-sec.key-mgmt=none`` to clear
    stale slots. That was the WEP bug: ``key-mgmt=none`` is WEP per
    NM 1.52 docs, not open. The new contract is:

    1. Switching from WPA-PSK to OPEN is a security-class drift.
    2. ``wan_up`` MUST delete + re-add (never modify) so the resulting
       profile has NO ``802-11-wireless-security`` section at all -
       the only nmcli shape that reads back as a truly open network.
    3. No ``key-mgmt=none`` appears in any argv, ever.
    """
    fresh_settings._save_wan_profile(_build_profile(ssid="DellEfficiency_Guest", psk_ref=None))
    name = f"meeting-scribe-sta-{_VALID_UUID}"
    fake_runner.nm_connections.add(name)
    # Stage the live profile as WPA-PSK (pre-rotation state).
    fake_runner.stage_live_profile(
        name,
        key_mgmt="wpa-psk",
        ssid="OldSsid",
        bssid="",
        band="",
        user_data="meeting-scribe.psk-ref = OLD_REF, meeting-scribe.psk-hash = deadbeefdeadbeef",
    )
    fresh_settings._set_wan_active_profile_id(_VALID_UUID)
    monkeypatch.setattr(secrets, "resolve_psk", lambda ref: "must-not-be-called")
    _run(wifi_wan.wan_up(_VALID_UUID))

    # Security-class drift → delete + add, no modify.
    delete_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "delete"]]
    add_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "add"]]
    modify_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "modify"]]
    assert len(delete_calls) == 1
    assert len(add_calls) == 1
    assert modify_calls == [], "modify path must never run on WPA→OPEN transition"

    # And the re-add is a pristine OPEN profile: NO wifi-sec.* args at
    # all (their absence is exactly what makes it truly open in NM).
    add = add_calls[0]
    for tok in add:
        assert not tok.startswith("wifi-sec."), f"open re-add must omit wifi-sec.* (saw {tok!r})"


def test_wan_up_wpa_network_still_sends_psk(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    """Regression: the OPEN branch must not break the existing WPA path."""
    fresh_settings._save_wan_profile(_build_profile())  # has psk_ref by default
    _run(wifi_wan.wan_up(_VALID_UUID))
    add = next(c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "add"])
    assert "wifi-sec.key-mgmt" in add
    assert add[add.index("wifi-sec.key-mgmt") + 1] == "wpa-psk"
    assert "wifi-sec.psk" in add


# ─── Association stamps + sticky weak-signal opt-in ───────────


def test_wan_up_success_stamps_channel_and_last_seen(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    """A successful wan_up records the channel it locked to (+ when) on
    the saved profile - that's what the CLI table / UI profile row show
    next to a pinned BSSID."""
    fresh_settings._save_wan_profile(_build_profile())
    _run(wifi_wan.wan_up(_VALID_UUID))
    prof = fresh_settings._find_wan_profile_by_id(_VALID_UUID)
    # The phase-3 preflight stub selects channel 44.
    assert prof["channel"] == 44
    assert isinstance(prof["last_seen"], str) and prof["last_seen"]
    # No weak-signal opt-in unless the operator forced one.
    assert not prof.get("allow_weak_signal")


def test_wan_up_weak_signal_opt_in_is_sticky(
    fresh_settings,
    fake_runner,
    stub_psk_resolver,
    stub_sta_iface_ensure,
    stub_reconcile,
    monkeypatch,
) -> None:
    """Forcing a weak uplink once persists the opt-in on the profile, and
    later plain wan_up calls (the reconciler's re-up) inherit it - else
    the reconcile tick fails the floor check forever and backs off."""
    seen: list[bool] = []
    stubbed_choose = wifi_wan.choose_target_bss  # phase-3 preflight stub

    def _spy(entries, *, profile_bssid, profile_band, allow_weak_signal=False):
        seen.append(allow_weak_signal)
        return stubbed_choose(
            entries,
            profile_bssid=profile_bssid,
            profile_band=profile_band,
            allow_weak_signal=allow_weak_signal,
        )

    monkeypatch.setattr(wifi_wan, "choose_target_bss", _spy)
    fresh_settings._save_wan_profile(_build_profile())
    _run(wifi_wan.wan_up(_VALID_UUID, allow_weak_signal=True))
    prof = fresh_settings._find_wan_profile_by_id(_VALID_UUID)
    assert prof["allow_weak_signal"] is True
    _run(wifi_wan.wan_up(_VALID_UUID))  # plain call - no explicit opt-in
    assert seen == [True, True]


# ─── wan_up serialization (debounce guard) ────────────────────


def test_wan_up_serializes_concurrent_callers(monkeypatch) -> None:
    """Two overlapping wan_up calls must NOT run concurrently.

    Inside the net daemon the reconcile loop and the REST handler both
    call wan_up in one event loop; overlapping ``nmcli con up`` on the
    same profile yields rc=4 "base network connection was interrupted"
    + deauth churn ("failed to join a few times"). The _WAN_UP_LOCK
    serializes them - the second caller waits for the first.
    """
    state = {"active": 0, "max_active": 0}

    async def _slow_impl(
        profile_id,
        *,
        retune_ap=True,
        force_retune=True,
        abort_if_clients=False,
        scan_channels=None,
        allow_weak_signal=False,
    ):
        state["active"] += 1
        state["max_active"] = max(state["max_active"], state["active"])
        try:
            await asyncio.sleep(0.05)  # hold the critical section
        finally:
            state["active"] -= 1
        return {"associated_bss": profile_id}

    monkeypatch.setattr(wifi_wan, "_wan_up_locked", _slow_impl)

    async def _drive() -> None:
        # Launch two wan_ups concurrently; the lock must serialize them.
        await asyncio.gather(wifi_wan.wan_up("a"), wifi_wan.wan_up("b"))

    asyncio.run(_drive())
    assert state["max_active"] == 1, "wan_up calls overlapped - lock not serializing"


def test_wan_down_serializes_with_wan_up(monkeypatch) -> None:
    """wan_down must wait for an in-flight wan_up (same _WAN_UP_LOCK) so a
    REST/CLI tear-down can't delete the NM profile mid-activation."""
    import meeting_scribe.wan_warp as wan_warp

    order: list[str] = []

    async def _down_locked():
        order.append("down")

    monkeypatch.setattr(wan_warp, "_wan_down_locked", _down_locked)

    async def _drive() -> None:
        # Fresh lock bound to THIS loop: the module-level _WAN_UP_LOCK
        # binds to whichever earlier test's loop first contended on it.
        monkeypatch.setattr(wifi_wan, "_WAN_UP_LOCK", asyncio.Lock())
        up_entered = asyncio.Event()

        async def _slow_up(profile_id, **_kw):
            order.append("up-start")
            up_entered.set()
            await asyncio.sleep(0.05)
            order.append("up-end")
            return {"associated_bss": profile_id}

        monkeypatch.setattr(wifi_wan, "_wan_up_locked", _slow_up)
        up_task = asyncio.create_task(wifi_wan.wan_up("a"))
        await up_entered.wait()  # wan_up definitively holds the lock now
        await wifi_wan.wan_down()
        await up_task

    asyncio.run(_drive())
    assert order == ["up-start", "up-end", "down"]


def test_wan_up_in_progress_reflects_lock(monkeypatch) -> None:
    """wan_up_in_progress() is True while a wan_up runs, False otherwise."""
    seen: dict[str, bool] = {}

    async def _impl(
        profile_id,
        *,
        retune_ap=True,
        force_retune=True,
        abort_if_clients=False,
        scan_channels=None,
        allow_weak_signal=False,
    ):
        seen["during"] = wifi_wan.wan_up_in_progress()
        return {"associated_bss": profile_id}

    monkeypatch.setattr(wifi_wan, "_wan_up_locked", _impl)

    assert wifi_wan.wan_up_in_progress() is False
    asyncio.run(wifi_wan.wan_up("a"))
    assert seen["during"] is True
    assert wifi_wan.wan_up_in_progress() is False


# ─── prefer-STA posture (uplink preference) ───────────────────


def test_sta_route_metric_prefer_sta_wins_over_lan(fresh_settings) -> None:
    """prefer_sta True → STA metric 50 (BELOW wired 100 → STA wins).
    prefer_sta False → 600 (ABOVE wired → LAN wins, STA standby).

    Regression: the old value was 200, which sits ABOVE wired's 100 - so
    "prefer STA" never actually beat a present LAN."""
    fresh_settings._set_wan_prefer_sta(True)
    assert wifi_wan._sta_route_metric() == 50
    assert wifi_wan._sta_route_metric() < wifi_wan.WIRED_TARGET_METRIC
    fresh_settings._set_wan_prefer_sta(False)
    assert wifi_wan._sta_route_metric() == 600


def test_apply_prefer_sta_restamps_metric_and_reapplies(
    fresh_settings, fake_runner, monkeypatch
) -> None:
    """apply_prefer_sta persists the setting, re-stamps the STA profile's
    route-metric, and runs `device reapply` - NOT wan_up (no AP retune)."""
    fresh_settings._save_wan_profile(_build_profile())
    fresh_settings._set_wan_active_profile_id(_VALID_UUID)

    async def _exists(name):
        return True

    async def _route():
        return "wlan_sta"

    monkeypatch.setattr(wifi_wan, "_nm_profile_exists", _exists)
    monkeypatch.setattr(wifi_wan, "_default_route_iface", _route)

    result = _run(wifi_wan.apply_prefer_sta(True))

    assert result["prefer_sta"] is True
    assert result["sta_metric"] == 50
    assert result["applied"] is True
    assert fresh_settings._effective_wan_prefer_sta() is True
    # Metric stamped via con modify with the right value.
    modify = next(c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "modify"])
    assert "ipv4.route-metric" in modify
    assert modify[modify.index("ipv4.route-metric") + 1] == "50"
    # Applied in place via device reapply (no re-associate, no AP touch).
    assert any(c[:3] == ["nmcli", "device", "reapply"] for c in fake_runner.calls)
    # Crucially NOT a wan_up path: no `con up` / `con add` churn.
    assert not any(c[:3] == ["nmcli", "con", "up"] for c in fake_runner.calls)


def test_apply_prefer_sta_no_active_profile_persists_only(
    fresh_settings, fake_runner, monkeypatch
) -> None:
    """No active STA profile → setting persisted, applied=False, no nmcli mutation."""

    async def _route():
        return "enP7s7"

    monkeypatch.setattr(wifi_wan, "_default_route_iface", _route)

    result = _run(wifi_wan.apply_prefer_sta(True))
    assert result["applied"] is False
    assert result["prefer_sta"] is True
    assert fresh_settings._effective_wan_prefer_sta() is True
    assert not any(c[:3] == ["nmcli", "con", "modify"] for c in fake_runner.calls)


def test_wan_up_co_channel_gate_aborts_off_channel(fresh_settings, monkeypatch) -> None:
    """retune_ap=False + the only visible BSS is off-channel => uplink_not_co_channel
    is raised BEFORE any STA bring-up, so the AP is never moved (co-channel-only)."""
    from meeting_scribe.wifi_sta import ScanEntry

    fresh_settings._save_wan_profile(_build_profile(psk_ref=None))  # open network

    async def _scan(**k):
        return [
            ScanEntry(
                bssid="aa:00:00:00:00:01",
                ssid="TestSSID",
                channel=48,  # off the AP's channel
                signal_dbm=-55.0,
                security="open",
            )
        ]

    async def _ap_ch():
        return 36

    import meeting_scribe.wifi as wifi_mod

    monkeypatch.setattr(wifi_wan, "scan_upstream", _scan)
    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_ch)

    with pytest.raises(wifi_wan.WanUpError) as ei:
        _run(wifi_wan.wan_up(_VALID_UUID, retune_ap=False, scan_channels=[36]))
    assert ei.value.code == "uplink_not_co_channel"
    assert ei.value.detail["current_channel"] == 36
    assert ei.value.detail["target_channel"] == 48


def _stub_dfs_retune_path(monkeypatch, fresh_settings, fake_runner):
    """Wire wan_up's preflight so a (bypassed-selection) BSS lands on a DFS
    channel and the coordinator's defensive guard refuses it. Returns the list
    capturing the kwargs passed to ``retune_ap_to``.
    """
    from meeting_scribe import wifi_coord
    from meeting_scribe.wifi_coord import RetuneResult

    fresh_settings._save_wan_profile(_build_profile(psk_ref=None))  # open network

    async def _scan(**k):
        return []

    def _choose(entries, *, profile_bssid, profile_band, allow_weak_signal=False):
        return wifi_wan.TargetBss(
            ssid="TestSSID", bssid="aa:00:00:00:00:09", band="a", channel=52, signal_dbm=-55.0
        )

    async def _ap_ch():
        return 36

    captured: list = []

    async def _retune(target, *, force=False):
        captured.append({"force": force, "channel": target.channel})
        return RetuneResult(
            applied=False,
            skipped=True,
            reason="dfs_refused",
            clients=0,
            target_channel=target.channel,
            target_band=target.band,
            current_channel=36,
            is_dfs=True,
        )

    import meeting_scribe.wifi as wifi_mod

    monkeypatch.setattr(wifi_wan, "scan_upstream", _scan)
    monkeypatch.setattr(wifi_wan, "choose_target_bss", _choose)
    monkeypatch.setattr(wifi_mod, "runtime_ap_channel", _ap_ch)
    monkeypatch.setattr(wifi_coord, "retune_ap_to", _retune)
    return captured


def test_wan_up_dfs_refused_maps_error_and_never_activates_sta(
    fresh_settings, fake_runner, monkeypatch
) -> None:
    """Defensive backstop: if the coordinator returns ``dfs_refused``, wan_up
    raises ``uplink_dfs_only`` and NEVER brings the STA up (so the serving AP is
    never torn down to chase a DFS uplink)."""
    captured = _stub_dfs_retune_path(monkeypatch, fresh_settings, fake_runner)

    with pytest.raises(wifi_wan.WanUpError) as ei:
        _run(wifi_wan.wan_up(_VALID_UUID))
    assert ei.value.code == "uplink_dfs_only"
    assert ei.value.detail["target_channel"] == 52
    assert ei.value.detail["current_channel"] == 36
    assert captured == [{"force": True, "channel": 52}]
    # No STA activation happened - the AP was left untouched.
    assert not any(c[:3] == ["nmcli", "con", "up"] for c in fake_runner.calls)
