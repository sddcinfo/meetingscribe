"""Captive-portal dnsmasq setup tests. Split out of test_wifi.py to stay
under the size ceiling."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from meeting_scribe import wifi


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


@pytest.fixture
def dnsmasq_conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect DNSMASQ_CAPTIVE_CONF to a per-test tmp path."""
    conf_dir = tmp_path / "dnsmasq-shared.d"
    conf_dir.mkdir()
    path = conf_dir / "captive-portal.conf"
    monkeypatch.setattr(wifi, "DNSMASQ_CONF_DIR", conf_dir)
    monkeypatch.setattr(wifi, "DNSMASQ_CAPTIVE_CONF", path)
    return path


# ── _setup_captive_portal ────────────────────────────────────────────


class TestCaptivePortalSetup:
    @patch("meeting_scribe.wifi._teardown_iptables")
    @patch("meeting_scribe.wifi._stop_portal_redirector")
    @patch("meeting_scribe.wifi.subprocess.run")
    def test_writes_dnsmasq_conf_with_dhcp_114(
        self,
        mock_run: MagicMock,
        mock_stop: MagicMock,
        mock_iptables: MagicMock,
        dnsmasq_conf: Path,
    ) -> None:
        # Capture what gets passed to `sudo tee`
        mock_run.return_value = _mk_completed()

        wifi._setup_captive_portal("10.42.0.1")

        tee_calls = [
            c
            for c in mock_run.call_args_list
            if any("tee" in str(a) for a in (c[0][0] if c[0] else []))
        ]
        assert len(tee_calls) >= 1, "Expected at least one sudo tee call"

        tee_call = tee_calls[-1]
        input_content = tee_call[1].get("input", "")

        # Must include at least one appliance mDNS hostname (sourced
        # from the cert SAN list - ``meeting-<pin>.local`` and
        # ``meeting-scribe-<id4>.local``). iOS CNA / Safari ask the
        # DHCP resolver (us) for these instead of multicasting; without
        # the override the post-auth redirect hangs on stuck DNS.
        assert "address=/meeting-" in input_content, (
            "expected appliance mDNS rewrites (meeting-<pin>.local etc.)"
        )
        # Regression A: the legacy catch-all wildcard MUST NOT come
        # back - it pinned every hostname to the AP and broke admin
        # upstream browsing after Phase H auth (2026-05-13).
        assert "address=/#/" not in input_content
        # Regression B: captive-probe hostnames MUST NOT be DNS-rewritten
        # to us. Pinning them to 10.42.0.1 makes iOS' HTTPS captive
        # probe hit our self-signed/wrong-name cert, which trips the
        # "Wi-Fi does not appear to be connected to the internet"
        # warning (GB10 test 2026-05-13). HTTP probes are caught at
        # the iptables layer (PREROUTING REDIRECT) and tcp/443 is
        # tcp-reset, which iOS reads as captive + falls back to the
        # DHCP-114 hint.
        for host in (
            "captive.apple.com",
            "connectivitycheck.gstatic.com",
            "www.msftconnecttest.com",
        ):
            assert f"address=/{host}/" not in input_content, (
                f"{host} must NOT be DNS-rewritten (breaks iOS HTTPS probe)"
            )
        # Must contain DHCP option 114 (RFC 8910)
        assert "dhcp-option=114" in input_content
        assert "http://10.42.0.1/" in input_content

    @patch("meeting_scribe.wifi._teardown_iptables")
    @patch("meeting_scribe.wifi._stop_portal_redirector")
    @patch("meeting_scribe.wifi.subprocess.run")
    def test_calls_mkdir_for_conf_dir(
        self,
        mock_run: MagicMock,
        mock_stop: MagicMock,
        mock_iptables: MagicMock,
        dnsmasq_conf: Path,
    ) -> None:
        mock_run.return_value = _mk_completed()

        wifi._setup_captive_portal("10.42.0.1")

        # First subprocess.run call should be mkdir
        first_call_args = mock_run.call_args_list[0][0][0]
        assert "mkdir" in first_call_args

    @patch("meeting_scribe.wifi._teardown_iptables")
    @patch("meeting_scribe.wifi._stop_portal_redirector")
    @patch("meeting_scribe.wifi.subprocess.run")
    def test_cleans_up_old_redirectors_and_iptables(
        self,
        mock_run: MagicMock,
        mock_stop: MagicMock,
        mock_iptables: MagicMock,
        dnsmasq_conf: Path,
    ) -> None:
        mock_run.return_value = _mk_completed()

        wifi._setup_captive_portal("10.42.0.1")

        mock_iptables.assert_called_once()
        mock_stop.assert_called_once()
