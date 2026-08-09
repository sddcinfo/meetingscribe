"""Security-token parsers - table-driven coverage.

These are pure-string tests; no nmcli / iw shell-outs. Locks the
classification matrix so a future NM/iw version-bump that changes the
token format breaks loudly here, not in the live scan flow.
"""

from __future__ import annotations

import pytest

from meeting_scribe.wifi_sta import (
    parse_security_from_iw_block,
    parse_security_from_nmcli,
)


@pytest.mark.parametrize(
    "field, expected",
    [
        # Plain open: nmcli emits "--" or empty.
        ("--", "open"),
        ("", "open"),
        ("   ", "open"),
        # OWE (Enhanced Open).
        ("OWE", "owe"),
        # OWE transition mode (some APs advertise both OWE-TM and the
        # bare OWE BSS). OWE takes precedence because we know how to
        # bring it up; the transition-mode bare-open BSS is a hint.
        ("OWE OWE-TM", "owe"),
        # WPA2 Personal - the classic.
        ("WPA2", "wpa2-psk"),
        # WPA2/WPA3 mixed: NM's wpa-psk handles both.
        ("WPA2 WPA3", "wpa2-psk"),
        # WPA3-SAE only (no WPA2/PSK token).
        ("WPA3 SAE", "wpa3-sae"),
        ("SAE", "wpa3-sae"),
        # Enterprise.
        ("WPA2 802.1X", "wpa-eap"),
        ("WPA3 802.1X", "wpa-eap"),
        # OWE precedence over WPA tokens (defensive - a misconfigured
        # AP could conceivably advertise both).
        ("WPA2 OWE", "owe"),
        # 802.1X precedence over plain PSK (an AP can advertise both,
        # but EAP is the operationally-relevant classification).
        ("WPA2 PSK 802.1X", "wpa-eap"),
        # WPA1 alone (very old AP) - still wpa-psk territory.
        ("WPA1", "wpa2-psk"),
        # Lowercase tokens - defensive (nmcli may change case).
        ("wpa2", "wpa2-psk"),
        ("owe", "owe"),
        # Garbage / unknown.
        ("CRAZY-NEW-CIPHER", "unknown"),
    ],
)
def test_nmcli_security_classification(field: str, expected: str) -> None:
    assert parse_security_from_nmcli(field) == expected


@pytest.mark.parametrize(
    "block, expected",
    [
        # Plain open - no RSN/WPA IE at all.
        (
            "BSSID: aa:bb:cc:00:00:01\n\tSSID: HotelGuest\n\tDS Parameter set: channel 6\n",
            "open",
        ),
        # OWE.
        (
            "BSSID: aa:bb:cc:00:00:02\n"
            "\tSSID: SecureGuest\n"
            "\tRSN:\n"
            "\t * Authentication suites: OWE\n",
            "owe",
        ),
        # SAE-only.
        (
            "BSSID: aa:bb:cc:00:00:03\n\tSSID: HomeSAE\n\tRSN:\n\t * Authentication suites: SAE\n",
            "wpa3-sae",
        ),
        # WPA2-PSK.
        (
            "BSSID: aa:bb:cc:00:00:04\n\tSSID: HomeWPA2\n\tRSN:\n\t * Authentication suites: PSK\n",
            "wpa2-psk",
        ),
        # Mixed WPA2-PSK + SAE (transition mode) → wpa2-psk (covers both).
        (
            "BSSID: aa:bb:cc:00:00:05\n"
            "\tSSID: MixedPSKSAE\n"
            "\tRSN:\n"
            "\t * Authentication suites: PSK SAE\n",
            "wpa2-psk",
        ),
        # Enterprise.
        (
            "BSSID: aa:bb:cc:00:00:06\n"
            "\tSSID: CorpWiFi\n"
            "\tRSN:\n"
            "\t * Authentication suites: IEEE 802.1X\n",
            "wpa-eap",
        ),
        # RSN present but no recognized suite - unknown.
        (
            "BSSID: aa:bb:cc:00:00:07\n"
            "\tSSID: FutureCipher\n"
            "\tRSN:\n"
            "\t * Authentication suites: NEW-FANGLED-AKM\n",
            "unknown",
        ),
    ],
)
def test_iw_block_security_classification(block: str, expected: str) -> None:
    assert parse_security_from_iw_block(block) == expected
