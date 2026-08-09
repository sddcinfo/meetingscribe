"""wifi_wan orchestrator suite - wan_up state machine, teardown, cleanup,
wired-link claim (part 1 of 2). Fixtures live in this dir's conftest.py;
shared helpers in _helpers.py. Split from the former tests/test_wifi_wan.py
to stay under the size ceiling."""

from __future__ import annotations

import pytest
from _helpers import _VALID_UUID, _VALID_UUID_2, _build_profile, _run

import meeting_scribe.wifi_wan as wifi_wan


def test_wan_up_fresh_state_adds_profile(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    fresh_settings._save_wan_profile(_build_profile())

    _run(wifi_wan.wan_up(_VALID_UUID))

    # Argv-level assertions
    add_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "add"]]
    assert len(add_calls) == 1, f"expected exactly one add, got {add_calls!r}"
    add = add_calls[0]
    name = f"meeting-scribe-sta-{_VALID_UUID}"
    assert name in add
    assert "ipv6.method" in add and add[add.index("ipv6.method") + 1] == "disabled"
    assert "wifi-sec.psk" in add
    psk = add[add.index("wifi-sec.psk") + 1]
    assert psk == "plaintext-for-UPSTREAM_WIFI_PSK"
    assert "connection.autoconnect" in add
    assert add[add.index("connection.autoconnect") + 1] == "no"
    assert "ipv4.route-metric" in add
    assert add[add.index("ipv4.route-metric") + 1] == "600"

    # Settings updated
    assert fresh_settings._effective_wan_active_profile_id() == _VALID_UUID
    # Reconcile fired
    assert stub_reconcile["calls"] >= 1


def test_wan_up_creates_owned_profile_with_ipv6_disabled(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    fresh_settings._save_wan_profile(_build_profile())
    _run(wifi_wan.wan_up(_VALID_UUID))
    add = next(c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "add"])
    # Plan hard-stop: must be "disabled", not "ignore".
    assert add[add.index("ipv6.method") + 1] == "disabled"


def test_wan_up_sets_per_iface_v6_sysctl_before_up(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    fresh_settings._save_wan_profile(_build_profile())
    _run(wifi_wan.wan_up(_VALID_UUID))
    sysctl_calls = [c for c in fake_runner.calls if c[:3] == ["sudo", "sysctl", "-w"]]
    up_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "up"]]
    assert any("net.ipv6.conf.wlan_sta.disable_ipv6=1" in c[3] for c in sysctl_calls)
    # The sysctl write must come BEFORE any nmcli con up.
    first_sysctl = fake_runner.calls.index(sysctl_calls[0])
    first_up = fake_runner.calls.index(up_calls[0])
    assert first_sysctl < first_up


# ─── wan_up: preserved profile (post-reboot recovery) ────────


def test_wan_up_legacy_profile_without_psk_stamp_recreated_once(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    """Post-reboot: profile keyfile exists but predates the user-data
    psk-hash stamping. Drift class is ``psk_rotation`` so wan_up must
    delete + re-add to re-stamp. After this one-time recreation the
    next wan_up sees the stamp and is a true no-op (see the
    ``no_drift_is_noop`` test below).

    Replaces the prior "modify in place" contract - modify can never
    touch ``wifi-sec.*`` cleanly (the old `_nm_modify_profile`
    deliberately emitted ``wifi-sec.key-mgmt=none`` for open profiles,
    which is WEP). The pristine path is always add or delete+add.
    """
    fresh_settings._save_wan_profile(_build_profile())
    # Simulate post-reboot: profile on disk, no psk-hash stamp yet.
    name = f"meeting-scribe-sta-{_VALID_UUID}"
    fake_runner.nm_connections.add(name)
    fake_runner.stage_live_profile(
        name,
        key_mgmt="wpa-psk",
        ssid="TestSSID",
        bssid="",
        band="",
        user_data="",  # no psk-hash → psk_rotation drift → recreate
    )
    fresh_settings._set_wan_active_profile_id(_VALID_UUID)

    _run(wifi_wan.wan_up(_VALID_UUID))

    delete_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "delete"]]
    add_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "add"]]
    modify_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "modify"]]
    assert len(delete_calls) >= 1 and name in delete_calls[0]
    assert len(add_calls) == 1, "legacy profile without stamp must be re-added"
    assert modify_calls == [], "modify path must NEVER run during a re-stamp recovery"

    # Final invariant: exactly one owned profile, named correctly.
    owned = [n for n in fake_runner.nm_connections if n.startswith("meeting-scribe-sta-")]
    assert owned == [name]


def test_wan_up_no_drift_is_noop(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    """Profile already on disk with correct security + matching psk-hash
    stamp → drift class is ``none`` → only ``con up`` runs. No add, no
    modify, no delete. The fast-path idempotency contract.
    """
    fresh_settings._save_wan_profile(_build_profile())
    fresh_settings._set_wan_active_profile_id(_VALID_UUID)
    name = f"meeting-scribe-sta-{_VALID_UUID}"
    fake_runner.nm_connections.add(name)
    # Stage the live profile so its psk-hash matches the desired one
    # (same plaintext + profile_id → same hash).
    expected_hash = wifi_wan._psk_hash("plaintext-for-UPSTREAM_WIFI_PSK", _VALID_UUID)
    # Stage the BSSID match too - Phase 3 always pins target.bssid
    # into the profile, so the diff needs the live profile to carry
    # that same BSSID to return ``none``. The autouse Phase 3 stub
    # returns ``aa:bb:cc:00:00:01`` as the target.
    fake_runner.stage_live_profile(
        name,
        key_mgmt="wpa-psk",
        ssid="TestSSID",
        bssid="aa:bb:cc:00:00:01",
        band="",
        user_data=f"meeting-scribe.psk-ref = UPSTREAM_WIFI_PSK, "
        f"meeting-scribe.psk-hash = {expected_hash}",
    )

    _run(wifi_wan.wan_up(_VALID_UUID))

    add_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "add"]]
    modify_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "modify"]]
    delete_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "delete"]]
    up_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "up"]]
    assert add_calls == []
    assert modify_calls == []
    assert delete_calls == []
    assert len(up_calls) == 1, "no-drift path must still ``con up`` (idempotent NM call)"


def test_wan_up_psk_rotation_forces_recreate(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    """Same psk_ref name, but the underlying age-store secret rotated:
    live psk-hash stamp differs from freshly-computed hash → drift
    class is ``psk_rotation`` → delete+add to swap the NM-stored PSK.
    """
    fresh_settings._save_wan_profile(_build_profile())
    fresh_settings._set_wan_active_profile_id(_VALID_UUID)
    name = f"meeting-scribe-sta-{_VALID_UUID}"
    fake_runner.nm_connections.add(name)
    fake_runner.stage_live_profile(
        name,
        key_mgmt="wpa-psk",
        ssid="TestSSID",
        bssid="",
        band="",
        # Same ref name, but a stale hash (matches a prior secret value).
        user_data="meeting-scribe.psk-ref = UPSTREAM_WIFI_PSK, "
        "meeting-scribe.psk-hash = stalehash00stale",
    )

    _run(wifi_wan.wan_up(_VALID_UUID))

    delete_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "delete"]]
    add_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "add"]]
    assert len(delete_calls) == 1
    assert len(add_calls) == 1
    # And the re-add stamps the *new* hash into the sidecar JSON.
    fresh_hash = wifi_wan._psk_hash("plaintext-for-UPSTREAM_WIFI_PSK", _VALID_UUID)
    stamp = wifi_wan._read_stamp(f"meeting-scribe-sta-{_VALID_UUID}")
    assert stamp["psk_hash"] == fresh_hash
    assert stamp["psk_ref"] == "UPSTREAM_WIFI_PSK"


def test_wan_up_psk_ref_rename_forces_recreate(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    """Operator points the profile at a different psk_ref name, but the
    stub resolver happens to return the same plaintext for both refs.
    Drift MUST be classified as ``security_class`` (not ``none`` or
    ``benign``) - the name change alone is enough to force recreate.

    A same-plaintext/different-ref case must never silently leave the
    stale NM credential in place.
    """
    # Build profile with the NEW ref name, then stage the live profile
    # with the OLD ref name. Stub resolver returns the same plaintext
    # for both, so the hash also matches.
    fresh_settings._save_wan_profile(_build_profile(psk_ref="NEW_REF"))
    fresh_settings._set_wan_active_profile_id(_VALID_UUID)
    name = f"meeting-scribe-sta-{_VALID_UUID}"
    fake_runner.nm_connections.add(name)

    # Override the resolver so OLD_REF and NEW_REF both yield the same
    # plaintext (the dangerous edge case).
    import meeting_scribe.server_support.secrets as _secrets_mod

    def _same_plaintext(_ref: str) -> str:
        return "same-plaintext-different-refs"

    import unittest.mock as _mock

    with _mock.patch.object(_secrets_mod, "resolve_psk", _same_plaintext):
        same_hash = wifi_wan._psk_hash("same-plaintext-different-refs", _VALID_UUID)
        fake_runner.stage_live_profile(
            name,
            key_mgmt="wpa-psk",
            ssid="TestSSID",
            bssid="",
            band="",
            user_data=f"meeting-scribe.psk-ref = OLD_REF, meeting-scribe.psk-hash = {same_hash}",
        )

        _run(wifi_wan.wan_up(_VALID_UUID))

    delete_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "delete"]]
    add_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "add"]]
    assert len(delete_calls) == 1, "psk_ref rename must trigger delete+add"
    assert len(add_calls) == 1
    # The re-add stamps NEW_REF into the sidecar JSON.
    stamp = wifi_wan._read_stamp(f"meeting-scribe-sta-{_VALID_UUID}")
    assert stamp["psk_ref"] == "NEW_REF"


def test_no_key_mgmt_none_anywhere(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    """Recursive guard: no argv across any wan_up path may contain
    ``wifi-sec.key-mgmt=none`` (WEP / static-keys sentinel that
    historically slipped in via the open-profile modify path).
    """
    # Drive a few representative wan_up paths.
    fresh_settings._save_wan_profile(_build_profile())
    fresh_settings._save_wan_profile(_build_profile(_VALID_UUID_2, psk_ref=None))

    # Fresh add (no live profile).
    _run(wifi_wan.wan_up(_VALID_UUID))
    # Fresh add of an OPEN profile.
    _run(wifi_wan.wan_up(_VALID_UUID_2))

    import itertools as _it

    for argv in fake_runner.calls:
        for k, v in _it.pairwise(argv):
            assert not (k == "wifi-sec.key-mgmt" and v == "none"), (
                f"forbidden WEP sentinel in argv: {argv!r}"
            )


def test_psk_hash_never_contains_plaintext(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    """The psk-hash stamp must be the 16-char hex digest, never the
    resolved plaintext PSK. Guards against accidentally leaking the
    secret into the sidecar stamps file.

    Also enforces that no nmcli argv carries the plaintext outside of
    ``wifi-sec.psk`` itself - the stamps live in the JSON sidecar, not
    on the command line.
    """
    fresh_settings._save_wan_profile(_build_profile())
    _run(wifi_wan.wan_up(_VALID_UUID))
    plaintext = "plaintext-for-UPSTREAM_WIFI_PSK"
    # Sidecar must NOT contain plaintext, AND must carry the 16-char hex hash.
    stamp = wifi_wan._read_stamp(f"meeting-scribe-sta-{_VALID_UUID}")
    assert plaintext not in stamp["psk_hash"], "plaintext PSK must never appear in psk_hash"
    assert plaintext not in stamp["psk_ref"], "plaintext PSK must never appear in psk_ref"
    import re as _re

    assert _re.fullmatch(r"[0-9a-f]{16}", stamp["psk_hash"]), (
        f"expected 16-char hex digest, got: {stamp['psk_hash']!r}"
    )
    # And no nmcli argv carries the plaintext except as the ``wifi-sec.psk`` value.
    for argv in fake_runner.calls:
        for i, tok in enumerate(argv):
            if tok == plaintext:
                prev = argv[i - 1] if i > 0 else ""
                assert prev == "wifi-sec.psk", (
                    f"plaintext PSK leaked into argv outside wifi-sec.psk: {argv!r}"
                )


def test_wan_up_profile_id_switch_deletes_old(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    """Switching from active=A to active=B must leave exactly one owned profile."""
    fresh_settings._save_wan_profile(_build_profile(_VALID_UUID))
    fresh_settings._save_wan_profile(_build_profile(_VALID_UUID_2, ssid="Other"))
    # Simulate A currently active + on disk.
    fake_runner.nm_connections.add(f"meeting-scribe-sta-{_VALID_UUID}")
    fresh_settings._set_wan_active_profile_id(_VALID_UUID)

    _run(wifi_wan.wan_up(_VALID_UUID_2))

    owned = sorted(n for n in fake_runner.nm_connections if n.startswith("meeting-scribe-sta-"))
    assert owned == [f"meeting-scribe-sta-{_VALID_UUID_2}"]
    assert fresh_settings._effective_wan_active_profile_id() == _VALID_UUID_2


def test_wan_up_unknown_id_raises(
    fresh_settings, fake_runner, stub_psk_resolver, stub_sta_iface_ensure, stub_reconcile
) -> None:
    with pytest.raises(ValueError, match="no wan profile"):
        _run(wifi_wan.wan_up(_VALID_UUID))


# ─── wan_down ─────────────────────────────────────────────────


def test_wan_down_removes_only_owned_profiles(
    fresh_settings, fake_runner, stub_psk_resolver, stub_reconcile
) -> None:
    fresh_settings._save_wan_profile(_build_profile())
    fresh_settings._set_wan_active_profile_id(_VALID_UUID)
    fake_runner.nm_connections.add(f"meeting-scribe-sta-{_VALID_UUID}")
    fake_runner.nm_connections.add("Wired connection 3")  # system profile, must not delete

    _run(wifi_wan.wan_down())

    assert "Wired connection 3" in fake_runner.nm_connections
    assert f"meeting-scribe-sta-{_VALID_UUID}" not in fake_runner.nm_connections
    assert fresh_settings._effective_wan_active_profile_id() is None


def test_wan_down_idempotent_when_nothing_active(
    fresh_settings, fake_runner, stub_psk_resolver, stub_reconcile
) -> None:
    """Calling wan_down without an active profile is a clean no-op."""
    _run(wifi_wan.wan_down())  # no exception
    assert fresh_settings._effective_wan_active_profile_id() is None


# ─── cleanup_orphan_sta_profiles ─────────────────────────────


def test_cleanup_orphan_sta_profiles_at_boot(fresh_settings, fake_runner, stub_reconcile) -> None:
    """An orphan (id != active) gets deleted at boot."""
    fresh_settings._save_wan_profile(_build_profile())
    fresh_settings._set_wan_active_profile_id(_VALID_UUID)
    fake_runner.nm_connections.add(f"meeting-scribe-sta-{_VALID_UUID}")
    fake_runner.nm_connections.add(f"meeting-scribe-sta-{_VALID_UUID_2}")  # stale orphan
    fake_runner.nm_connections.add("Wired connection 3")  # bystander

    deleted = _run(wifi_wan.cleanup_orphan_sta_profiles())

    assert deleted == 1
    # Active stays. Bystander stays. Orphan gone.
    assert f"meeting-scribe-sta-{_VALID_UUID}" in fake_runner.nm_connections
    assert f"meeting-scribe-sta-{_VALID_UUID_2}" not in fake_runner.nm_connections
    assert "Wired connection 3" in fake_runner.nm_connections


def test_cleanup_preserves_active_profile_across_reboot(
    fresh_settings, fake_runner, stub_reconcile
) -> None:
    """Plan hard-stop boundary: the active profile MUST persist across reboot.

    v1 design accepts the PSK exposure trade-off - admin doesn't have
    to re-``wan up`` after reboot. If cleanup ever deletes the active
    profile, that contract is broken.
    """
    fresh_settings._save_wan_profile(_build_profile())
    fresh_settings._set_wan_active_profile_id(_VALID_UUID)
    fake_runner.nm_connections.add(f"meeting-scribe-sta-{_VALID_UUID}")

    deleted = _run(wifi_wan.cleanup_orphan_sta_profiles())

    assert deleted == 0
    assert f"meeting-scribe-sta-{_VALID_UUID}" in fake_runner.nm_connections


def test_cleanup_with_no_active_profile_wipes_all_owned(
    fresh_settings, fake_runner, stub_reconcile
) -> None:
    """If no profile is active, every owned profile is an orphan."""
    fake_runner.nm_connections.add(f"meeting-scribe-sta-{_VALID_UUID}")
    fake_runner.nm_connections.add(f"meeting-scribe-sta-{_VALID_UUID_2}")
    deleted = _run(wifi_wan.cleanup_orphan_sta_profiles())
    assert deleted == 2
    owned = [n for n in fake_runner.nm_connections if n.startswith("meeting-scribe-sta-")]
    assert owned == []


# ─── claim_wired_profile ─────────────────────────────────────


def test_claim_wired_profile_returns_active_name(fake_runner) -> None:
    fake_runner.respond_prefix(
        ["nmcli", "-t", "-f", "NAME,DEVICE", "con", "show", "--active"],
        stdout="lo:lo\nWired connection 3:enP7s7\ndocker0:docker0\n",
    )
    fake_runner.respond_prefix(
        ["nmcli", "-t", "-f", "ipv4.route-metric", "con", "show", "Wired connection 3"],
        stdout="ipv4.route-metric:-1\n",
    )
    claim = _run(wifi_wan.claim_wired_profile())
    assert claim is not None
    assert claim.name == "Wired connection 3"
    # NM convention: -1 = unset (auto). We surface as None.
    assert claim.prior_metric is None


def test_claim_wired_profile_returns_none_when_no_active(fake_runner) -> None:
    fake_runner.respond_prefix(
        ["nmcli", "-t", "-f", "NAME,DEVICE", "con", "show", "--active"],
        stdout="lo:lo\n",
    )
    assert _run(wifi_wan.claim_wired_profile()) is None


def test_claim_wired_profile_idempotent(fake_runner) -> None:
    """Two consecutive claims must yield identical results."""
    fake_runner.respond_prefix(
        ["nmcli", "-t", "-f", "NAME,DEVICE", "con", "show", "--active"],
        stdout="Wired connection 3:enP7s7\n",
    )
    fake_runner.respond_prefix(
        ["nmcli", "-t", "-f", "ipv4.route-metric", "con", "show", "Wired connection 3"],
        stdout="ipv4.route-metric:600\n",
    )
    first = _run(wifi_wan.claim_wired_profile())
    second = _run(wifi_wan.claim_wired_profile())
    assert first == second
    assert first is not None and first.prior_metric == 600


def test_enforce_wired_metric_skips_when_already_at_target(fake_runner) -> None:
    fake_runner.respond_prefix(
        ["nmcli", "-t", "-f", "ipv4.route-metric", "con", "show", "Wired connection 3"],
        stdout="ipv4.route-metric:100\n",
    )
    changed = _run(wifi_wan.enforce_wired_metric("Wired connection 3", target=100))
    assert changed is False
    # No con modify issued.
    assert not any(c[:3] == ["nmcli", "con", "modify"] for c in fake_runner.calls)


def test_enforce_wired_metric_applies_when_drifted(fake_runner) -> None:
    fake_runner.respond_prefix(
        ["nmcli", "-t", "-f", "ipv4.route-metric", "con", "show", "Wired connection 3"],
        stdout="ipv4.route-metric:600\n",
    )
    changed = _run(wifi_wan.enforce_wired_metric("Wired connection 3", target=100))
    assert changed is True
    modify_calls = [c for c in fake_runner.calls if c[:3] == ["nmcli", "con", "modify"]]
    assert any(
        "ipv4.route-metric" in c and c[c.index("ipv4.route-metric") + 1] == "100"
        for c in modify_calls
    )


def test_scan_upstream_aborts_when_clients_connected(monkeypatch) -> None:
    """abort_if_clients=True raises clients_connected BEFORE the disruptive
    rescan, so the periodic reconcile never sweeps the radio out from under a
    connected client (also fail-SAFE: unknown count aborts too)."""
    import meeting_scribe.wan_scan as wan_scan
    import meeting_scribe.wifi as wifi_mod
    import meeting_scribe.wifi_sta as wifi_sta

    async def _no_vif():
        return False  # scan would fall back to the AP iface; we abort before it

    async def _one_client():
        return 1

    ran = {"rescan": 0}

    async def _run_guard(*a, **k):
        ran["rescan"] += 1
        return None

    monkeypatch.setattr(wifi_sta, "sta_iface_ensure", _no_vif)
    monkeypatch.setattr(wifi_mod, "runtime_ap_station_count_or_unknown", _one_client)
    monkeypatch.setattr(wan_scan._wan, "_run", _run_guard)

    with pytest.raises(wan_scan.WanUpError) as ei:
        _run(wan_scan.scan_upstream(abort_if_clients=True))
    assert ei.value.code == "clients_connected"
    assert ran["rescan"] == 0  # never reached the rescan

    # Unknown count also aborts (fail-safe).
    async def _unknown():
        return None

    monkeypatch.setattr(wifi_mod, "runtime_ap_station_count_or_unknown", _unknown)
    with pytest.raises(wan_scan.WanUpError):
        _run(wan_scan.scan_upstream(abort_if_clients=True))


def test_scan_upstream_channels_uses_iw_single_freq_no_full_rescan(monkeypatch) -> None:
    """channels=[ch] does a single-frequency iw scan (radio stays on the AP's
    channel) and NEVER runs the full ``nmcli dev wifi rescan`` that would sweep the
    serving AP off-channel. This is the co-channel-only reconcile probe."""
    import subprocess

    import meeting_scribe.wan_scan as wan_scan
    import meeting_scribe.wifi_sta as wifi_sta

    async def _vif():
        return True

    class _FakePath:
        def __init__(self, *a):
            pass

        def exists(self):
            return True

    iw_out = (
        "BSS aa:bb:cc:00:00:01(on wlan_sta)\n"
        "\tfreq: 5180\n"
        "\tsignal: -55.00 dBm\n"
        "\tSSID: Upstream\n"
        "BSS aa:bb:cc:00:00:02(on wlan_sta)\n"  # off-channel, filtered out
        "\tfreq: 5240\n"
        "\tsignal: -50.00 dBm\n"
        "\tSSID: OtherNet\n"
    )
    calls: list[list[str]] = []

    async def _run_capture(argv, **k):
        calls.append(list(argv))
        if "iw" in argv and "scan" in argv:
            return subprocess.CompletedProcess(argv, 0, iw_out, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(wifi_sta, "sta_iface_ensure", _vif)
    monkeypatch.setattr(wan_scan._wan, "Path", _FakePath)
    monkeypatch.setattr(wan_scan._wan, "_run", _run_capture)

    entries = _run(wan_scan.scan_upstream(channels=[36]))

    assert not any(a[:4] == ["nmcli", "dev", "wifi", "rescan"] for a in calls), (
        "must not run the full off-channel rescan"
    )
    iw_scans = [a for a in calls if "iw" in a and "scan" in a]
    assert len(iw_scans) == 1
    assert "5180" in iw_scans[0] and "5240" not in iw_scans[0]  # only the AP channel
    assert [e.channel for e in entries] == [36]  # off-channel BSS filtered out
    assert entries[0].ssid == "Upstream"


def test_enforce_wired_preferred_pins_when_wired_present(monkeypatch) -> None:
    """Wired LAN present at metric 700 => enforce_wired_metric pins it to 100."""
    import meeting_scribe.wan_scan as wan_scan

    async def _claim():
        return wan_scan.WiredClaim(name="Wired connection 3", prior_metric=700)

    seen = {}

    async def _enforce(name, target=100):
        seen["name"] = name
        seen["target"] = target
        return True

    monkeypatch.setattr(wan_scan, "claim_wired_profile", _claim)
    monkeypatch.setattr(wan_scan, "enforce_wired_metric", _enforce)
    assert _run(wan_scan.enforce_wired_preferred()) is True
    assert seen == {"name": "Wired connection 3", "target": 100}


def test_enforce_wired_preferred_noop_when_wired_down(monkeypatch) -> None:
    """No active wired connection => no-op, never raises."""
    import meeting_scribe.wan_scan as wan_scan

    async def _claim_none():
        return None

    monkeypatch.setattr(wan_scan, "claim_wired_profile", _claim_none)
    assert _run(wan_scan.enforce_wired_preferred()) is False


def test_enforce_wired_preferred_swallows_errors(monkeypatch) -> None:
    """A wired-metric hiccup must never break the reconcile tick."""
    import meeting_scribe.wan_scan as wan_scan

    async def _boom():
        raise RuntimeError("nmcli down")

    monkeypatch.setattr(wan_scan, "claim_wired_profile", _boom)
    assert _run(wan_scan.enforce_wired_preferred()) is False
