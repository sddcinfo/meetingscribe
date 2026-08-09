"""Tests for meeting_scribe.wifi - WiFi hotspot state machine.

Ported from ``sddc-cli/tests/test_hotspot_reconcile.py`` and extended
with tests for the new wifi module APIs (build_config, firewalls,
captive portal setup, live config builder, teardown invariants).

All subprocess invocations are mocked at the ``meeting_scribe.wifi``
module scope so no real nmcli/iptables/wpa_cli/iw commands are ever run.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from meeting_scribe import wifi
from meeting_scribe.server_support import settings_store as _settings_store


def _mk_completed(
    stdout: str = "",
    stderr: str = "",
    returncode: int = 0,
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["sudo", "nmcli"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


# ── Shared fixtures ───────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _reset_settings_cache() -> None:
    """Clear the module-level settings cache between tests."""
    _settings_store._settings_cache = None
    _settings_store._settings_cache_mtime = 0.0


@pytest.fixture(autouse=True)
def _reset_ap_state_cache() -> None:
    """Drop wifi's TTL-cached AP state between tests so values from
    one test don't bleed into the next."""
    wifi._invalidate_ap_state_cache()


@pytest.fixture
def state_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect HOTSPOT_STATE_FILE to a per-test tmp path."""
    path = tmp_path / "meeting-hotspot.json"
    monkeypatch.setattr(wifi, "HOTSPOT_STATE_FILE", path)
    return path


@pytest.fixture
def settings_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect SETTINGS_OVERRIDE_FILE to a per-test tmp path."""
    path = tmp_path / "settings.json"
    monkeypatch.setattr(_settings_store, "SETTINGS_OVERRIDE_FILE", path)
    monkeypatch.setattr(wifi, "SETTINGS_OVERRIDE_FILE", path)
    return path


def _load(path: Path) -> dict:
    return json.loads(path.read_text())


# ── _parse_nmcli_fields ───────────────────────────────────────────────


class TestParseNmcliFields:
    def test_basic_colon_separated(self) -> None:
        out = "802-11-wireless.ssid:Dell Demo 7EC2\n802-11-wireless-security.psk:4EEF0ACA\n"
        fields = wifi._parse_nmcli_fields(out)
        assert fields["802-11-wireless.ssid"] == "Dell Demo 7EC2"
        assert fields["802-11-wireless-security.psk"] == "4EEF0ACA"

    def test_value_contains_colon(self) -> None:
        out = "802-11-wireless.ssid:Coffee: Shop WiFi\n"
        fields = wifi._parse_nmcli_fields(out)
        assert fields["802-11-wireless.ssid"] == "Coffee: Shop WiFi"

    def test_empty_and_garbage_lines_ignored(self) -> None:
        out = "\ngarbage\na:1\n\nb:2\n"
        fields = wifi._parse_nmcli_fields(out)
        assert fields == {"a": "1", "b": "2"}


# ── _nmcli_read_live_ap_credentials ───────────────────────────────────


class TestReadLiveAPCredentials:
    @patch("meeting_scribe.wifi.subprocess.run")
    def test_happy_path(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed(
            stdout=("802-11-wireless.ssid:Dell Demo 7EC2\n802-11-wireless-security.psk:4EEF0ACA\n"),
        )
        assert wifi._nmcli_read_live_ap_credentials() == ("Dell Demo 7EC2", "4EEF0ACA")

    @patch("meeting_scribe.wifi.subprocess.run")
    def test_nmcli_error_returns_none(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed(returncode=1, stderr="no such connection")
        assert wifi._nmcli_read_live_ap_credentials() is None

    @patch("meeting_scribe.wifi.subprocess.run")
    def test_empty_ssid_returns_none(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed(
            stdout="802-11-wireless.ssid:\n802-11-wireless-security.psk:\n",
        )
        assert wifi._nmcli_read_live_ap_credentials() is None


# ── _nmcli_ap_is_active ──────────────────────────────────────────────


class TestAPIsActive:
    @patch("meeting_scribe.wifi.subprocess.run")
    def test_active(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed(
            stdout="DellDemo-AP:wlP9s9\nWired:enP7s7\n",
        )
        assert wifi._nmcli_ap_is_active() is True

    @patch("meeting_scribe.wifi.subprocess.run")
    def test_inactive(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed(stdout="Wired:enP7s7\n")
        assert wifi._nmcli_ap_is_active() is False

    @patch("meeting_scribe.wifi.subprocess.run")
    def test_nmcli_error(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed(returncode=1)
        assert wifi._nmcli_ap_is_active() is False


# ── _wait_for_ap_active ──────────────────────────────────────────────


class TestWaitForAPActive:
    @patch("meeting_scribe.wifi.time.sleep")
    @patch("meeting_scribe.wifi._nmcli_ap_is_active")
    def test_returns_true_when_immediately_active(
        self,
        mock_is_active: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        mock_is_active.return_value = True
        assert wifi._wait_for_ap_active(timeout=5) is True

    @patch("meeting_scribe.wifi.time.sleep")
    @patch("meeting_scribe.wifi._nmcli_ap_is_active")
    def test_returns_true_after_auto_retry(
        self,
        mock_is_active: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        # Simulate: False, False, True (NM auto-retry succeeds on 3rd poll)
        mock_is_active.side_effect = [False, False, True]
        assert wifi._wait_for_ap_active(timeout=30) is True

    @patch("meeting_scribe.wifi.time.sleep")
    @patch("meeting_scribe.wifi._nmcli_ap_is_active")
    def test_returns_false_on_timeout(
        self,
        mock_is_active: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        mock_is_active.return_value = False
        # timeout=0 means the loop body won't execute at all
        assert wifi._wait_for_ap_active(timeout=0) is False


# ── _write_hotspot_state_sync ────────────────────────────────────────


class TestWriteHotspotStateSync:
    @patch("meeting_scribe.wifi._nmcli_ap_is_active", return_value=True)
    @patch("meeting_scribe.wifi._nmcli_read_live_ap_credentials")
    def test_writes_when_ap_active(
        self,
        mock_read: MagicMock,
        mock_active: MagicMock,
        state_file: Path,
    ) -> None:
        mock_read.return_value = ("Dell Meeting 1618", "")
        assert wifi._write_hotspot_state_sync() is True
        state = _load(state_file)
        assert state["ssid"] == "Dell Meeting 1618"
        assert state["password"] == ""
        assert state["ap_ip"] == wifi.AP_IP
        assert state["port"] == 80
        # Default mode is admin post-2026-05-26 meeting-mode strip.
        assert state["mode"] == "admin"

    @patch("meeting_scribe.wifi._nmcli_ap_is_active", return_value=True)
    @patch("meeting_scribe.wifi._nmcli_read_live_ap_credentials")
    def test_writes_with_admin_mode(
        self,
        mock_read: MagicMock,
        mock_active: MagicMock,
        state_file: Path,
    ) -> None:
        mock_read.return_value = ("Dell Admin", "ADMINPASS")
        wifi._write_hotspot_state_sync(mode="admin")
        state = _load(state_file)
        assert state["mode"] == "admin"

    @patch("meeting_scribe.wifi._nmcli_read_live_ap_credentials")
    def test_no_ap_leaves_file_alone(
        self,
        mock_read: MagicMock,
        state_file: Path,
    ) -> None:
        """Transient nmcli failure must NOT clobber the previous state file."""
        state_file.write_text(
            '{"ssid": "previous", "password": "PREVPASS", "ap_ip": "10.42.0.1", "port": 80}\n',
        )
        mock_read.return_value = None
        assert wifi._write_hotspot_state_sync() is False
        assert _load(state_file) == {
            "ssid": "previous",
            "password": "PREVPASS",
            "ap_ip": "10.42.0.1",
            "port": 80,
        }

    @patch("meeting_scribe.wifi._nmcli_ap_is_active", return_value=True)
    @patch("meeting_scribe.wifi._nmcli_read_live_ap_credentials")
    def test_atomic_write_no_tmp_siblings(
        self,
        mock_read: MagicMock,
        mock_active: MagicMock,
        state_file: Path,
    ) -> None:
        mock_read.return_value = ("Dell Demo 7EC2", "4EEF0ACA")
        wifi._write_hotspot_state_sync()
        siblings = list(state_file.parent.iterdir())
        assert siblings == [state_file]


# ── _stop_portal_redirector (captive portal cross-writer cleanup) ─────


class TestCaptivePortalCleanup:
    @patch("meeting_scribe.wifi.subprocess.run")
    def test_stop_removes_all_pid_files(
        self,
        mock_run: MagicMock,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """_stop_portal_redirector must clean up both meeting-scribe's own
        PID files AND sddc-cli's PID file so no stale listeners remain."""
        our_pid = tmp_path / "meeting-captive-portal.pid"
        scribe_80 = tmp_path / "meeting-captive-80.pid"
        scribe_443 = tmp_path / "meeting-captive-443.pid"

        our_pid.write_text("99991")
        scribe_80.write_text("99992")
        scribe_443.write_text("99993")

        monkeypatch.setattr(wifi, "PORTAL_PID_FILE", our_pid)
        monkeypatch.setattr(
            wifi,
            "MEETING_SCRIBE_PORTAL_PID_FILES",
            (scribe_80, scribe_443),
        )
        # subprocess.run is mocked globally; pkill calls won't actually kill
        mock_run.return_value = _mk_completed()

        wifi._stop_portal_redirector()

        assert not our_pid.exists()
        assert not scribe_80.exists()
        assert not scribe_443.exists()

    @patch("meeting_scribe.wifi.subprocess.run")
    def test_stop_tolerant_of_missing_files(
        self,
        mock_run: MagicMock,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If no stale PID files exist, _stop_portal_redirector is a no-op."""
        monkeypatch.setattr(
            wifi,
            "PORTAL_PID_FILE",
            tmp_path / "nonexistent.pid",
        )
        monkeypatch.setattr(
            wifi,
            "MEETING_SCRIBE_PORTAL_PID_FILES",
            (tmp_path / "also-nonexistent-80.pid", tmp_path / "also-nonexistent-443.pid"),
        )
        mock_run.return_value = _mk_completed()

        wifi._stop_portal_redirector()  # must not raise


# ── _effective_regdomain (configurable regdomain) ─────────────────────


class TestConfigurableRegdomain:
    def test_default_when_no_override_file(
        self,
        settings_file: Path,
    ) -> None:
        assert wifi._effective_regdomain() == "JP"

    def test_override_file_wins(self, settings_file: Path) -> None:
        settings_file.write_text('{"wifi_regdomain": "US"}\n')
        assert wifi._effective_regdomain() == "US"

    def test_override_lowercase_normalized(self, settings_file: Path) -> None:
        settings_file.write_text('{"wifi_regdomain": "de"}\n')
        assert wifi._effective_regdomain() == "DE"

    def test_malformed_override_falls_back_to_default(
        self,
        settings_file: Path,
    ) -> None:
        settings_file.write_text("not json at all")
        assert wifi._effective_regdomain() == "JP"

    def test_non_string_override_falls_back(
        self,
        settings_file: Path,
    ) -> None:
        settings_file.write_text('{"wifi_regdomain": 42}\n')
        assert wifi._effective_regdomain() == "JP"

    def test_regdomain_modprobe_path_format(self) -> None:
        assert wifi._regdomain_modprobe_path("JP") == Path("/etc/modprobe.d/cfg80211-jp.conf")
        assert wifi._regdomain_modprobe_path("us") == Path("/etc/modprobe.d/cfg80211-us.conf")

    @patch("meeting_scribe.server_support.regdomain._current_regdomain")
    @patch("meeting_scribe.server_support.regdomain.subprocess.run")
    def test_ensure_regdomain_uses_override(
        self,
        mock_run: MagicMock,
        mock_current: MagicMock,
        settings_file: Path,
    ) -> None:
        settings_file.write_text('{"wifi_regdomain": "DE"}\n')
        mock_current.side_effect = ["00", "DE"]
        mock_run.return_value = _mk_completed(returncode=0)

        assert wifi._ensure_regdomain() is True
        call_args = mock_run.call_args[0][0]
        assert "DE" in call_args
        assert "JP" not in call_args


# ── Non-DFS-only AP channel policy ────────────────────────────────────


class TestBuildConfigChannelPolicy:
    """The AP beacons on non-DFS channels only, enforced at config-build.

    A DFS AP channel would trap the radio in a 60 s+ CAC blackout
    before it could beacon, so ``build_config`` rejects it outright
    instead of granting a longer activation deadline (the old
    three-regime CAC ceiling is gone with it).
    """

    def test_non_dfs_5ghz_channels_accepted(self) -> None:
        for ch in (36, 40, 44, 48, 149, 153, 157, 161, 165):
            cfg = wifi.build_config("admin", band="a", channel=ch)
            assert cfg.channel == ch

    def test_two_point_four_ghz_channels_accepted(self) -> None:
        for ch in (1, 6, 11, 13):
            cfg = wifi.build_config("admin", band="bg", channel=ch)
            assert cfg.channel == ch

    def test_dfs_channels_rejected(self) -> None:
        for ch in (52, 56, 60, 64, 100, 104, 120, 124, 128, 132, 136, 140, 144):
            with pytest.raises(ValueError, match="non-DFS"):
                wifi.build_config("admin", band="a", channel=ch)

    def test_out_of_band_channels_rejected(self) -> None:
        with pytest.raises(ValueError, match="non-DFS"):
            wifi.build_config("admin", band="bg", channel=36)
        with pytest.raises(ValueError, match="non-DFS"):
            wifi.build_config("admin", band="a", channel=6)

    def test_off_mode_skips_channel_validation(self) -> None:
        # ``off`` is a placeholder config that never brings an AP up.
        cfg = wifi.build_config("off", channel=52)
        assert cfg.mode == "off"


# ── AP-iface hijack sweep ─────────────────────────────────────────────


class TestSweepForeignProfilesOnApIface:
    """Defense against the ``nmcli dev wifi connect`` foot-gun.

    If a foreign NM profile (typically a hand-typed ``nmcli dev wifi
    connect SSID`` that landed on the AP iface for lack of an
    explicit ``--ifname wlan_sta``) hijacks ``wlP9s9``, hostapd will
    never start - the wiphy can only be in one mode. The sweep is
    invoked at lifespan startup AND before every ``_bring_up_ap`` so
    the hijack can be silently healed without operator intervention.
    """

    @pytest.fixture(autouse=True)
    def _splat_radio_unclaimed(self):
        # These tests exercise the sweep itself; the splat radio-ownership guard is
        # covered separately. Pin "not owned" so the sweep runs deterministically and
        # never depends on a live /run/splatfarm/radio-claimed marker on the host.
        with patch("meeting_scribe.wifi_ap_state._splat_owns_radio", return_value=False):
            yield

    @patch("meeting_scribe.wifi._run_nmcli_sync")
    def test_deletes_external_sta_profile_on_ap_iface(self, mock_run: MagicMock) -> None:
        # First call: con show - DellDemo-AP + foreign MarriottBonvoy
        # both actively bound to wlP9s9. No inactive-wifi profiles, so
        # no Class B probes fire.
        list_resp = _mk_completed(
            stdout=(
                "DellDemo-AP:wlP9s9:802-11-wireless\n"
                "MarriottBonvoy:wlP9s9:802-11-wireless\n"
                "Wired connection 3:enP7s7:802-3-ethernet\n"
            )
        )
        # Then per-foreign-name: con down + con delete.
        mock_run.side_effect = [list_resp, _mk_completed(), _mk_completed()]

        deleted = wifi._sweep_foreign_profiles_on_ap_iface()
        assert deleted == ["MarriottBonvoy"]
        # DellDemo-AP must NEVER be touched by the sweep.
        commands = [tuple(call.args[0]) for call in mock_run.call_args_list]
        for cmd in commands:
            assert "DellDemo-AP" not in cmd, f"sweep must not act on DellDemo-AP: {cmd!r}"

    @patch("meeting_scribe.wifi._run_nmcli_sync")
    def test_empty_when_no_foreign_profiles(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed(
            stdout=(
                "DellDemo-AP:wlP9s9:802-11-wireless\nWired connection 3:enP7s7:802-3-ethernet\n"
            )
        )
        assert wifi._sweep_foreign_profiles_on_ap_iface() == []
        # Only the list call should happen - no Class B probes (no
        # inactive wifi profiles to inspect), no down/delete attempts.
        assert mock_run.call_count == 1

    @patch("meeting_scribe.wifi._run_nmcli_sync")
    def test_robust_to_nmcli_list_failure(self, mock_run: MagicMock) -> None:
        """``nmcli con show`` failure must NOT raise - defensive sweep
        is best-effort by design (loud log line, empty return)."""
        mock_run.return_value = _mk_completed(returncode=2, stderr="boom")
        assert wifi._sweep_foreign_profiles_on_ap_iface() == []

    @patch("meeting_scribe.wifi._run_nmcli_sync")
    def test_handles_colon_in_connection_name(self, mock_run: MagicMock) -> None:
        """nmcli -t escapes ``:`` inside name fields with ``\\:`` -
        ``Hotel\\:Marriott`` must round-trip as ``Hotel:Marriott``."""
        list_resp = _mk_completed(
            stdout=("DellDemo-AP:wlP9s9:802-11-wireless\nHotel\\:Marriott:wlP9s9:802-11-wireless\n")
        )
        mock_run.side_effect = [list_resp, _mk_completed(), _mk_completed()]
        deleted = wifi._sweep_foreign_profiles_on_ap_iface()
        assert deleted == ["Hotel:Marriott"]

    @patch("meeting_scribe.wifi._run_nmcli_sync")
    def test_continues_when_delete_partially_fails(self, mock_run: MagicMock) -> None:
        """A failed delete on one foreign profile must not block sweep
        of the others. Names processed in sorted order so the assertion
        below pins behaviour deterministically."""
        list_resp = _mk_completed(
            stdout=(
                "DellDemo-AP:wlP9s9:802-11-wireless\n"
                "StuckProfile:wlP9s9:802-11-wireless\n"
                "OkProfile:wlP9s9:802-11-wireless\n"
            )
        )
        # Sort-order: OkProfile < StuckProfile. So Ok runs first.
        mock_run.side_effect = [
            list_resp,
            _mk_completed(),  # con down OkProfile
            _mk_completed(),  # con delete OkProfile
            _mk_completed(),  # con down StuckProfile
            _mk_completed(returncode=2, stderr="permission denied"),  # con delete StuckProfile
        ]
        deleted = wifi._sweep_foreign_profiles_on_ap_iface()
        assert deleted == ["OkProfile"], "must continue past a failed delete and keep sweeping"

    @patch("meeting_scribe.wifi._run_nmcli_sync")
    def test_class_b_sweeps_pinned_but_inactive(self, mock_run: MagicMock) -> None:
        """Class B: a wifi profile with ``connection.interface-name=wlP9s9``
        but not currently active. Without sweeping, NM would auto-claim
        the AP iface with this profile at next boot/AP-down and silently
        recreate the hijack. The Class B probe queries each inactive
        wifi profile's pin and deletes the matches.
        """
        list_resp = _mk_completed(
            stdout=(
                # Class A: DellDemo-AP active on wlP9s9 - preserved.
                "DellDemo-AP:wlP9s9:802-11-wireless\n"
                # Class B candidate: a wifi profile with no DEVICE
                # (inactive) - needs the Class B pin lookup.
                "MarriottBonvoy::802-11-wireless\n"
                # Class B non-candidate: an STA profile pinned to
                # wlan_sta (the legitimate upstream path) - preserved.
                "meeting-scribe-sta-abc:wlan_sta:802-11-wireless\n"
                "Wired connection 3:enP7s7:802-3-ethernet\n"
            )
        )
        # Class B probe order: only wifi profiles get inspected.
        # DellDemo-AP filtered out as same-name as AP_CON_NAME.
        pin_marriott = _mk_completed(stdout="connection.interface-name:wlP9s9\n")
        pin_sta = _mk_completed(stdout="connection.interface-name:wlan_sta\n")
        mock_run.side_effect = [
            list_resp,
            pin_marriott,
            pin_sta,
            _mk_completed(),  # con down MarriottBonvoy
            _mk_completed(),  # con delete MarriottBonvoy
        ]
        deleted = wifi._sweep_foreign_profiles_on_ap_iface()
        assert deleted == ["MarriottBonvoy"]

    @patch("meeting_scribe.wifi._run_nmcli_sync")
    def test_preserves_sta_profiles_on_wlan_sta(self, mock_run: MagicMock) -> None:
        """The upstream STA path (``meeting-scribe-sta-*`` on
        ``wlan_sta``) is legitimate operator intent - the sweep must
        leave those completely alone even though they're wifi-type."""
        list_resp = _mk_completed(
            stdout=(
                "DellDemo-AP:wlP9s9:802-11-wireless\n"
                "meeting-scribe-sta-2560139d:wlan_sta:802-11-wireless\n"
            )
        )
        pin_sta = _mk_completed(stdout="connection.interface-name:wlan_sta\n")
        mock_run.side_effect = [list_resp, pin_sta]
        assert wifi._sweep_foreign_profiles_on_ap_iface() == []


# ── build_config ──────────────────────────────────────────────────────


class TestWifiConfig:
    def test_admin_mode_ignores_legacy_ssid_and_password(self, settings_file: Path) -> None:
        """Single posture: admin mode is OWE (open) and the SSID is fixed
        by convention (``Dell Meeting <pin>``). Any legacy ``admin_ssid`` /
        ``admin_password`` overrides in settings.json are ignored."""
        settings_file.write_text(
            json.dumps(
                {
                    "admin_ssid": "My Admin Net",
                    "admin_password": "STALE_LEGACY_PSK",
                }
            )
            + "\n"
        )
        cfg = wifi.build_config("admin")
        assert cfg.mode == "admin"
        # Legacy custom SSID ignored - convention wins.
        assert cfg.ssid != "My Admin Net"
        assert cfg.ssid.startswith(f"{wifi.DEFAULT_ADMIN_SSID} ")
        # No WPA-PSK comes out of build_config - empty + OWE.
        assert cfg.password == ""
        assert cfg.security == "open"

    def test_admin_mode_no_password_generated_when_missing(
        self,
        settings_file: Path,
    ) -> None:
        """An unset ``admin_password`` must NOT trigger random PSK
        generation - the AP is OWE."""
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        settings_file.write_text("{}\n")
        cfg = wifi.build_config("admin")
        assert cfg.ssid.startswith(f"{wifi.DEFAULT_ADMIN_SSID} ")
        assert cfg.password == ""
        assert cfg.security == "open"

    def test_admin_mode_ssid_is_convention(
        self,
        settings_file: Path,
    ) -> None:
        """SSID is ``Dell Meeting <4-digit-pin>``."""
        cfg = wifi.build_config("admin")
        assert cfg.ssid.startswith(f"{wifi.DEFAULT_ADMIN_SSID} ")
        suffix = cfg.ssid.rsplit(" ", 1)[-1]
        assert suffix.isdigit() and len(suffix) == 4

    def test_off_mode(
        self,
        settings_file: Path,
    ) -> None:
        cfg = wifi.build_config("off")
        assert cfg.mode == "off"
        assert cfg.ssid == ""
        assert cfg.password == ""

    def test_invalid_mode_raises(
        self,
        settings_file: Path,
    ) -> None:
        with pytest.raises(ValueError, match="Invalid wifi mode"):
            wifi.build_config("bogus")

    def test_regdomain_from_settings(self, settings_file: Path) -> None:
        settings_file.write_text('{"wifi_regdomain": "US"}\n')
        cfg = wifi.build_config("admin")
        assert cfg.regdomain == "US"

    def test_wifi_config_is_frozen(
        self,
        settings_file: Path,
    ) -> None:
        cfg = wifi.build_config("admin")
        with pytest.raises(AttributeError):
            cfg.ssid = "mutated"  # type: ignore[misc]


# ── _build_live_config ────────────────────────────────────────────────


class TestBuildLiveConfig:
    @patch("meeting_scribe.wifi.subprocess.run")
    @patch("meeting_scribe.wifi._nmcli_ap_is_active", return_value=True)
    def test_builds_from_nmcli(
        self,
        mock_active: MagicMock,
        mock_run: MagicMock,
        state_file: Path,
        settings_file: Path,
    ) -> None:
        # First call: _nmcli_read_live_ap_credentials (via _run_nmcli_sync)
        creds_result = _mk_completed(
            stdout=(
                "802-11-wireless.ssid:Dell Demo ABCD\n802-11-wireless-security.psk:TESTPASS1\n"
            ),
        )
        # Second call: band/channel read
        band_result = _mk_completed(
            stdout=("802-11-wireless.band:a\n802-11-wireless.channel:149\n"),
        )
        mock_run.side_effect = [creds_result, band_result]

        state_file.write_text(
            json.dumps(
                {
                    "ssid": "Dell Demo ABCD",
                    "password": "TESTPASS1",
                    "ap_ip": "10.42.0.1",
                    "port": 80,
                    "mode": "admin",
                }
            )
            + "\n"
        )

        cfg = wifi._build_live_config()
        assert cfg is not None
        assert cfg.ssid == "Dell Demo ABCD"
        assert cfg.password == "TESTPASS1"
        assert cfg.channel == 149
        assert cfg.band == "a"
        assert cfg.mode == "admin"
        assert cfg.regdomain == "JP"

    @patch("meeting_scribe.wifi._nmcli_ap_is_active", return_value=False)
    def test_returns_none_when_inactive(
        self,
        mock_active: MagicMock,
    ) -> None:
        assert wifi._build_live_config() is None

    @patch("meeting_scribe.wifi.subprocess.run")
    @patch("meeting_scribe.wifi._nmcli_ap_is_active", return_value=True)
    def test_returns_none_when_creds_unreadable(
        self,
        mock_active: MagicMock,
        mock_run: MagicMock,
    ) -> None:
        mock_run.return_value = _mk_completed(returncode=1)
        assert wifi._build_live_config() is None

    @patch("meeting_scribe.wifi.subprocess.run")
    @patch("meeting_scribe.wifi._nmcli_ap_is_active", return_value=True)
    def test_defaults_when_band_channel_missing(
        self,
        mock_active: MagicMock,
        mock_run: MagicMock,
        state_file: Path,
        settings_file: Path,
    ) -> None:
        creds_result = _mk_completed(
            stdout=("802-11-wireless.ssid:Demo\n802-11-wireless-security.psk:PSK123\n"),
        )
        # Band/channel query returns empty
        band_result = _mk_completed(returncode=1)
        mock_run.side_effect = [creds_result, band_result]

        state_file.write_text('{"mode": "meeting"}\n')

        cfg = wifi._build_live_config()
        assert cfg is not None
        assert cfg.band == wifi.DEFAULT_BAND
        assert cfg.channel == wifi.DEFAULT_CHANNEL


# ── _bring_up_ap Step-0 fast-path: fresh probe, no spurious bounce ─────


def test_bring_up_ap_fast_path_uses_fresh_probe(settings_file, state_file, monkeypatch) -> None:
    """A repair fired off a stale/transient cached-False must NOT bounce a
    healthy AP. The Step-0 idempotent fast-path re-probes with
    ``bypass_cache=True`` (fresh, under ``_wifi_lock``), so when the AP is
    actually active on the desired config it returns without any con
    modify/up (no radio bounce, no dropped guests)."""
    import asyncio

    from meeting_scribe import wifi_lifecycle

    cfg = wifi.build_config("admin")
    expected_km = "" if cfg.security == "open" else "sae"

    is_active = MagicMock(return_value=True)
    run_sync = MagicMock(
        return_value=_mk_completed(
            stdout=(
                f"802-11-wireless.band:{cfg.band}\n"
                f"802-11-wireless.channel:{cfg.channel}\n"
                f"802-11-wireless-security.key-mgmt:{expected_km}\n"
            )
        )
    )
    monkeypatch.setattr(wifi_lifecycle, "_splat_owns_radio", lambda: False)
    monkeypatch.setattr(wifi_lifecycle, "_ensure_ap_autoconnect_disabled", MagicMock())
    monkeypatch.setattr(wifi_lifecycle, "_nmcli_ap_is_active", is_active)
    monkeypatch.setattr(
        wifi_lifecycle, "_nmcli_read_live_ap_credentials", lambda: (cfg.ssid, "psk")
    )
    monkeypatch.setattr(wifi_lifecycle, "_run_nmcli_sync", run_sync)
    monkeypatch.setattr(wifi_lifecycle, "_ap_iface_has_gateway_ip", lambda: True)
    monkeypatch.setattr(wifi_lifecycle, "_write_hotspot_state_sync", MagicMock())

    asyncio.run(wifi_lifecycle._bring_up_ap(cfg))

    # The Step-0 liveness probe must be the FRESH one, so a stale cache cannot
    # mislead a healthy AP into a bounce.
    assert any(call.kwargs.get("bypass_cache") is True for call in is_active.call_args_list), (
        "Step-0 must probe _nmcli_ap_is_active(bypass_cache=True)"
    )
    # Fast-path returned: the AP was NOT bounced (no mutating nmcli verb issued).
    mutating = {"up", "modify", "add", "delete", "down"}
    for call in run_sync.call_args_list:
        argv = call.args[0] if call.args else []
        assert not (mutating & set(argv)), f"unexpected AP mutation on fast-path: {argv}"


# ── Firewall rules ────────────────────────────────────────────────────


class TestSimpleFirewall:
    """Phase H replaced the per-mode meeting/admin firewalls with a
    single AP-iface-scoped INPUT + FORWARD allowlist (dual-stack).
    Setup-mode + operating-mode share the same posture; only the
    SSID + auth differ between them."""

    @patch("meeting_scribe.wifi.subprocess.run")
    def test_accepts_443_and_80_drops_rest(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed()
        wifi._apply_simple_firewall()
        rules_applied = []
        for c in mock_run.call_args_list:
            args = c[0][0] if c[0] else c[1].get("args", [])
            rule_str = " ".join(str(a) for a in args)
            rules_applied.append(rule_str)
        # Admin/setup HTTPS ACCEPT'd on AP iface
        assert any("--dport 443" in r and "ACCEPT" in r for r in rules_applied), (
            "Simple firewall must ACCEPT port 443 on AP iface"
        )
        # Captive HTTP ACCEPT'd
        assert any("--dport 80" in r and "ACCEPT" in r for r in rules_applied), (
            "Simple firewall must ACCEPT port 80 on AP iface"
        )
        # Default-DROP on AP iface (not REJECT - fail-quiet)
        assert any(
            f"-i {wifi.WIFI_IFACE}" in r and "DROP" in r and "--dport" not in r
            for r in rules_applied
        ), "Simple firewall must DROP unmatched AP-iface traffic"

    @patch("meeting_scribe.wifi.subprocess.run")
    def test_dual_stack_v4_and_v6(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed()
        wifi._apply_simple_firewall()
        binaries = set()
        for c in mock_run.call_args_list:
            args = c[0][0] if c[0] else c[1].get("args", [])
            for token in args:
                if token in ("iptables", "ip6tables"):
                    binaries.add(token)
        assert binaries == {"iptables", "ip6tables"}, (
            f"simple firewall must invoke both v4 + v6: got {binaries}"
        )

    @patch("meeting_scribe.wifi.subprocess.run")
    def test_blocks_forward_egress(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed()
        wifi._apply_simple_firewall()
        rules_applied = []
        for c in mock_run.call_args_list:
            args = c[0][0] if c[0] else c[1].get("args", [])
            rules_applied.append(" ".join(str(a) for a in args))
        # ! -o lo egress DROP from AP iface
        assert any("FORWARD" in r and "! -o lo" in r and "DROP" in r for r in rules_applied), (
            "Simple firewall must block AP-iface egress to non-loopback"
        )


# ── _teardown_ap never writes settings ───────────────────────────────


class TestTeardownDoesNotPersist:
    """_teardown_ap clears the state file and radio but must NEVER write
    settings.json - only the public wifi_down() writes settings."""

    @patch("meeting_scribe.wifi.subprocess.run")
    @patch("meeting_scribe.wifi._nmcli_ap_is_active", return_value=False)
    @patch("meeting_scribe.wifi._nmcli_connection_exists", return_value=False)
    def test_teardown_does_not_touch_settings(
        self,
        mock_exists: MagicMock,
        mock_active: MagicMock,
        mock_run: MagicMock,
        state_file: Path,
        settings_file: Path,
    ) -> None:
        import asyncio

        # Seed the state file (stale "meeting" mode left over from a
        # pre-2026-05-26 install - wifi_down must still leave settings
        # alone even when the persisted mode is no longer a valid one).
        state_file.write_text('{"ssid": "Demo", "mode": "meeting"}\n')
        settings_file.write_text('{"wifi_mode": "meeting"}\n')
        settings_mtime_before = settings_file.stat().st_mtime

        asyncio.run(wifi._teardown_ap())

        # State file should be cleared
        assert not state_file.exists()
        # Settings file should be UNTOUCHED - teardown is read-only on
        # settings, even when the value is now-invalid legacy junk.
        assert settings_file.exists()
        assert settings_file.stat().st_mtime == settings_mtime_before
        assert _load(settings_file) == {"wifi_mode": "meeting"}


# ── Admin password: build_config reads but wifi_status_sync never leaks


class TestAdminPasswordWriteOnly:
    """build_config reads admin_password from settings so it can configure
    the AP, but wifi_status_sync must return the live credentials from
    nmcli (same source-of-truth as the state file), never from settings."""

    @patch("meeting_scribe.wifi.subprocess.run")
    @patch("meeting_scribe.wifi._nmcli_ap_is_active", return_value=True)
    @patch("meeting_scribe.wifi._nmcli_read_live_ap_credentials")
    @patch("meeting_scribe.wifi._wpa_supplicant_ap_security", return_value=None)
    @patch(
        "meeting_scribe.server_support.regdomain._current_regdomain",
        return_value="JP",
    )
    def test_status_returns_live_password_not_settings(
        self,
        mock_reg: MagicMock,
        mock_sec: MagicMock,
        mock_creds: MagicMock,
        mock_active: MagicMock,
        mock_run: MagicMock,
        state_file: Path,
        settings_file: Path,
    ) -> None:
        # Settings has the configured password
        settings_file.write_text(
            json.dumps(
                {
                    "wifi_mode": "admin",
                    "admin_ssid": "Admin Net",
                    "admin_password": "SETTINGS_SECRET",
                }
            )
            + "\n"
        )

        # nmcli reports different live credentials
        mock_creds.return_value = ("Admin Net", "LIVE_SECRET")
        mock_run.return_value = _mk_completed()

        state_file.write_text(
            json.dumps(
                {
                    "ssid": "Admin Net",
                    "password": "LIVE_SECRET",
                    "ap_ip": "10.42.0.1",
                    "port": 80,
                    "mode": "admin",
                }
            )
            + "\n"
        )

        status = wifi.wifi_status_sync()
        # The password in status comes from nmcli, not settings
        assert status["password"] == "LIVE_SECRET"
        assert status["password"] != "SETTINGS_SECRET"
