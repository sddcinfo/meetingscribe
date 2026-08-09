"""AP autoconnect=no enforcement (daemon-owned activation). Split out of
test_wifi.py to stay under the size ceiling."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import meeting_scribe.wifi  # noqa: F401  (loads wifi_lifecycle for the patch target)


class TestEnsureApAutoconnectDisabled:
    """Daemon-owned activation: the AP profile must be autoconnect=no so NM
    cannot pre-activate it on the wrong channel and race the daemon's bring-up
    into a drift bounce. Idempotent + non-bouncing (modifies a property only)."""

    @staticmethod
    def _cp(argv, rc=0, out="", err=""):
        import subprocess

        return subprocess.CompletedProcess(argv, rc, out, err)

    @patch("meeting_scribe.wifi_lifecycle._run_nmcli_sync")
    def test_migrates_existing_autoconnect_yes(self, mock_run: MagicMock) -> None:
        from meeting_scribe import wifi_lifecycle

        calls: list[list[str]] = []

        def _fake(argv, timeout=None):
            calls.append(argv)
            if argv[:2] == ["-t", "-f"]:
                return self._cp(
                    argv, 0, "connection.autoconnect:yes\nconnection.autoconnect-priority:10\n"
                )
            return self._cp(argv, 0)

        mock_run.side_effect = _fake
        wifi_lifecycle._ensure_ap_autoconnect_disabled()
        modify = [c for c in calls if c[:2] == ["con", "modify"]]
        assert len(modify) == 1
        assert "connection.autoconnect" in modify[0]
        assert modify[0][modify[0].index("connection.autoconnect") + 1] == "no"

    @patch("meeting_scribe.wifi_lifecycle._run_nmcli_sync")
    def test_noop_when_already_disabled(self, mock_run: MagicMock) -> None:
        from meeting_scribe import wifi_lifecycle

        calls: list[list[str]] = []

        def _fake(argv, timeout=None):
            calls.append(argv)
            return self._cp(
                argv, 0, "connection.autoconnect:no\nconnection.autoconnect-priority:0\n"
            )

        mock_run.side_effect = _fake
        wifi_lifecycle._ensure_ap_autoconnect_disabled()
        assert [c for c in calls if c[:2] == ["con", "modify"]] == []

    @patch("meeting_scribe.wifi_lifecycle._run_nmcli_sync")
    def test_noop_when_profile_absent(self, mock_run: MagicMock) -> None:
        from meeting_scribe import wifi_lifecycle

        calls: list[list[str]] = []

        def _fake(argv, timeout=None):
            calls.append(argv)
            return self._cp(argv, 10, "", "no such connection")

        mock_run.side_effect = _fake
        wifi_lifecycle._ensure_ap_autoconnect_disabled()
        assert [c for c in calls if c[:2] == ["con", "modify"]] == []


class TestApIfaceHasGatewayIp:
    """The fast-path no-op must require the shared gateway IP to be PRESENT.
    NM can mark a method=shared AP 'activated' without applying 10.42.0.1 (the
    autoconnect pre-activation race), leaving clients with a lease but no
    reachable gateway. The probe gates that half-up state."""

    @staticmethod
    def _cp(rc=0, out="", err=""):
        import subprocess

        return subprocess.CompletedProcess(["ip"], rc, out, err)

    @patch("meeting_scribe.wifi_lifecycle.subprocess.run")
    def test_true_when_gateway_ip_present(self, mock_run: MagicMock) -> None:
        from meeting_scribe import wifi_lifecycle

        mock_run.return_value = self._cp(
            0, "9: wlP9s9    inet 10.42.0.1/24 brd 10.42.0.255 scope global wlP9s9\n"
        )
        assert wifi_lifecycle._ap_iface_has_gateway_ip() is True

    @patch("meeting_scribe.wifi_lifecycle.subprocess.run")
    def test_false_when_no_ipv4(self, mock_run: MagicMock) -> None:
        from meeting_scribe import wifi_lifecycle

        mock_run.return_value = self._cp(0, "")  # iface up but no inet line
        assert wifi_lifecycle._ap_iface_has_gateway_ip() is False

    @patch("meeting_scribe.wifi_lifecycle.subprocess.run")
    def test_false_when_different_ip(self, mock_run: MagicMock) -> None:
        from meeting_scribe import wifi_lifecycle

        mock_run.return_value = self._cp(0, "9: wlP9s9 inet 169.254.1.1/16 scope link\n")
        assert wifi_lifecycle._ap_iface_has_gateway_ip() is False

    @patch("meeting_scribe.wifi_lifecycle.subprocess.run")
    def test_false_on_probe_error(self, mock_run: MagicMock) -> None:
        from meeting_scribe import wifi_lifecycle

        mock_run.side_effect = OSError("no ip tool")
        assert wifi_lifecycle._ap_iface_has_gateway_ip() is False
