"""Concurrent STA + AP - virtual-interface lifecycle, NM profile staging,
keyfile validation, channel preflight, layered egress check.

Plan 2 v36 mainline: the GB10's MT7925 radio runs AP-only via wifi.py
→ NetworkManager. This module owns the STA virtual interface
(``wlan_sta``) so the appliance can connect to an upstream WiFi while
continuing to host the meeting hotspot.

The functions here are **pure code** wrapping nmcli/iw shellouts via
list-form argv - no shell strings, no string interpolation. The
firewall side of the story (MS_FWD egress isolation when
``sta_iface_present=True``) lives in :mod:`meeting_scribe.firewall`.

End-to-end on-hardware verification needs the MT7925 radio + a second
SSID; the unit tests here drive the parsers + state predicates with
synthetic ``iw``/``nmcli`` text.
"""

from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from meeting_scribe.wifi_channels import freq_to_channel

logger = logging.getLogger(__name__)


STA_IFACE = "wlan_sta"
PHY_DEFAULT = "phy0"
AP_IFACE_DEFAULT = "wlP9s9"


# ── Markers (Plan 2 §B.4 / R3) ──────────────────────────────────


STA_DEGRADED_MARKER = Path("/var/lib/meeting-scribe/STA-DEGRADED")
REPAIR_NEEDED_MARKER = Path("/var/lib/meeting-scribe/REPAIR-NEEDED")


def write_sta_degraded(reason: str) -> None:
    """Plan 2 §A: write the STA-DEGRADED marker so subsequent boots
    know to skip auto-recovery and surface the failure to the operator.
    """
    STA_DEGRADED_MARKER.parent.mkdir(parents=True, exist_ok=True)
    STA_DEGRADED_MARKER.write_text(
        f"sta degraded at {time.strftime('%Y-%m-%dT%H:%M:%S')}: {reason}\n",
        encoding="utf-8",
    )


def clear_sta_degraded() -> None:
    """Operator clears the marker to re-enable STA recovery on next boot."""
    STA_DEGRADED_MARKER.unlink(missing_ok=True)


def write_repair_needed(reason: str) -> None:
    REPAIR_NEEDED_MARKER.parent.mkdir(parents=True, exist_ok=True)
    REPAIR_NEEDED_MARKER.write_text(
        f"repair needed at {time.strftime('%Y-%m-%dT%H:%M:%S')}: {reason}\n",
        encoding="utf-8",
    )


# ── Subprocess helper ───────────────────────────────────────────


async def _run(argv: list[str], *, timeout: float = 10.0) -> subprocess.CompletedProcess:
    loop = asyncio.get_running_loop()

    def _blocking() -> subprocess.CompletedProcess:
        return subprocess.run(  # noqa: S603
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )

    return await loop.run_in_executor(None, _blocking)


# ── Security classification ─────────────────────────────────────


# The set of upstream-WiFi security types we recognise across the
# stack. The mapping to nmcli ``wifi-sec.key-mgmt`` is the single
# source of truth - everything else (UI labels, CLI flags, profile
# validation, the diff machinery in ``wifi_wan._profile_drift``) keys
# off this enum.
#
# Mapping to nmcli ``wifi-sec.key-mgmt``:
# open → (no wifi-sec section at all - distinct from
# key-mgmt=none, which is WEP and forbidden by our
# architecture).
# owe → ``owe`` (Opportunistic Wireless Encryption, RFC 8110)
# wpa2-psk → ``wpa-psk`` (also serves WPA3-SAE clients via NM's
# transition-mode handling)
# wpa3-sae → ``sae`` (WPA3 personal only, PMF required)
# wpa-eap → ``wpa-eap`` (WPA2/3 Enterprise - credential model TBD)
# unknown → cannot connect (scan-side fallback for unrecognized
# tokens; UI/CLI surface it as such and reject create)
Security = Literal["open", "owe", "wpa2-psk", "wpa3-sae", "wpa-eap", "unknown"]


def parse_security_from_nmcli(field: str) -> Security:
    """Classify the ``SECURITY`` column of ``nmcli -t -f ... dev wifi list``.

    nmcli emits a space-separated token list per BSS:

      ``"--"``           → plain open
      ``"OWE"``          → OWE (Enhanced Open)
      ``"WPA2"``         → WPA2 Personal
      ``"WPA2 WPA3"``    → WPA2+WPA3 mixed-mode personal (transition)
      ``"WPA3"``         → WPA3-SAE only
      ``"WPA3 SAE"``     → WPA3-SAE only (explicit)
      ``"SAE"``          → WPA3-SAE only
      ``"WPA2 802.1X"``  → WPA2-Enterprise

    Precedence rules (top-to-bottom):
      1. ``OWE``     beats everything else (operationally relevant).
      2. ``802.1X``  beats PSK tokens (EAP intent wins).
      3. ``WPA2``/``WPA1``/``WPA`` (legacy PSK family) - wpa2-psk,
         which NM's ``wpa-psk`` key-mgmt handles for both PMK paths
         when paired with a WPA3-capable peer.
      4. ``WPA3``/``SAE`` alone (without a WPA2/WPA1 token) - wpa3-sae,
         the SAE-only branch (PMF required).
    """
    if not field or field.strip() in ("", "--"):
        return "open"
    tokens = field.upper().split()
    if "OWE" in tokens:
        return "owe"
    if "802.1X" in tokens:
        return "wpa-eap"
    has_wpa_legacy = any(t in tokens for t in ("WPA2", "WPA1", "WPA"))
    has_sae_or_wpa3 = any(t in tokens for t in ("SAE", "WPA3"))
    if has_wpa_legacy:
        # Includes ``WPA2 WPA3`` transition mode - NM's wpa-psk
        # key-mgmt handles both PMK paths via the same auth flow.
        return "wpa2-psk"
    if has_sae_or_wpa3:
        return "wpa3-sae"
    return "unknown"


def parse_security_from_iw_block(block: str) -> Security:
    """Classify the security of a BSS from an ``iw dev scan`` block.

    ``iw`` exposes the IE structure verbatim; we parse the
    Authentication-suites line(s) instead of guessing from RSN
    presence. WPA1 / WPA2 / RSN may appear individually or together
    depending on the AP's transition-mode advertisement; OWE only
    shows up under RSN.
    """
    # OWE: RSN with the OWE AKM (00:0f:ac:18). iw reports as
    # ``Authentication suites: OWE`` in modern releases.
    if re.search(r"^\s*\*\s*Authentication suites:[^\n]*\bOWE\b", block, re.MULTILINE):
        return "owe"
    if re.search(r"^\s*\*\s*Authentication suites:[^\n]*\bIEEE 802\.1X\b", block, re.MULTILINE):
        return "wpa-eap"
    sae = bool(re.search(r"^\s*\*\s*Authentication suites:[^\n]*\bSAE\b", block, re.MULTILINE))
    psk = bool(re.search(r"^\s*\*\s*Authentication suites:[^\n]*\bPSK\b", block, re.MULTILINE))
    if sae and not psk:
        return "wpa3-sae"
    if psk:
        # Mixed (PSK + SAE) is treated as wpa2-psk for create purposes;
        # NM's wpa-psk handles both. The scan-side distinction is
        # informational only.
        return "wpa2-psk"
    # No RSN/WPA IE at all → genuinely open.
    if "RSN:" not in block and "WPA:" not in block:
        return "open"
    # RSN present but no recognized suite - newer cipher we don't know.
    return "unknown"


# ── iw scan parsers ─────────────────────────────────────────────


@dataclass(frozen=True)
class ScanEntry:
    """One row from ``iw dev wlan_sta scan`` (or the equivalent
    nmcli ``dev wifi list`` parse).

    ``security`` is the canonical classification - used by the UI,
    the connect-path branch, and the diff machinery. ``rsn_present``
    used to live here as a boolean; replaced by the richer enum so
    OWE / SAE / EAP / open can be told apart end-to-end.
    """

    bssid: str
    ssid: str
    channel: int
    signal_dbm: float
    security: Security
    # Center frequency in MHz when the scan source reports it. Channel numbers
    # alone can't tell a 6 GHz BSS apart from 2.4 GHz (5955 MHz maps to
    # "channel 1"), so the non-DFS classifier in wan_scan keys off this. None
    # only for legacy/synthetic rows that predate the field.
    freq_mhz: int | None = None


_BSSID_RE = re.compile(r"^BSS\s+([0-9a-f:]{17})", re.IGNORECASE | re.MULTILINE)
_SSID_RE = re.compile(r"^\s+SSID:\s+(.+)$", re.MULTILINE)
_CHAN_RE = re.compile(r"^\s+(?:freq|primary channel):\s+(\d+)", re.MULTILINE)
_SIGNAL_RE = re.compile(r"^\s+signal:\s+(-?\d+(?:\.\d+)?)\s+dBm", re.MULTILINE)


def parse_iw_scan(text: str) -> list[ScanEntry]:
    """Parse the indent-blocked output of ``iw dev wlan_sta scan``.

    Returns one :class:`ScanEntry` per BSS. Entries lacking an SSID
    or channel are skipped (hidden networks aren't scannable here).
    The parser is line-oriented and tolerant of variations in iw
    output across kernel versions.
    """
    out: list[ScanEntry] = []
    blocks = re.split(r"^BSS\s+", text, flags=re.IGNORECASE | re.MULTILINE)[1:]
    for block in blocks:
        head = block.split("\n", 1)[0]
        bssid_match = re.match(r"([0-9a-f:]{17})", head, re.IGNORECASE)
        if not bssid_match:
            continue
        bssid = bssid_match.group(1).lower()
        ssid_m = re.search(r"^\s*SSID:\s+(.+)$", block, re.MULTILINE)
        if not ssid_m:
            continue
        ssid = ssid_m.group(1).strip()
        # iw prints a 'freq: NNNN' line for every BSS; capture it so the
        # non-DFS classifier can tell 5/6 GHz apart from a colliding channel
        # number. It's also the fallback source for the channel itself.
        freq_m = re.search(r"^\s*freq:\s+(\d+)", block, re.MULTILINE)
        freq_mhz = int(freq_m.group(1)) if freq_m else None
        chan_m = re.search(
            r"^\s*(?:DS Parameter set:\s+channel\s+|primary channel:\s+)(\d+)",
            block,
            re.MULTILINE,
        )
        if not chan_m:
            # Best-effort: convert the freq we already parsed.
            if freq_mhz is not None:
                chan = _freq_to_channel(freq_mhz)
                if chan is None:
                    continue
            else:
                continue
        else:
            chan = int(chan_m.group(1))
        signal_m = re.search(r"^\s*signal:\s+(-?\d+(?:\.\d+)?)", block, re.MULTILINE)
        signal = float(signal_m.group(1)) if signal_m else -100.0
        out.append(
            ScanEntry(
                bssid=bssid,
                ssid=ssid,
                channel=chan,
                signal_dbm=signal,
                security=parse_security_from_iw_block(block),
                freq_mhz=freq_mhz,
            )
        )
    return out


# Canonical freq→channel math lives in the dependency-free
# ``wifi_channels`` leaf; kept under the historical private name here
# because the scan parsers and their tests reach it as
# ``wifi_sta._freq_to_channel``.
_freq_to_channel = freq_to_channel


# ── Channel preflight ───────────────────────────────────────────


def channel_preflight(
    *,
    target_ssid: str,
    target_bssid: str | None,
    ap_channel: int,
    scan: list[ScanEntry],
) -> tuple[bool, str | None]:
    """Plan 2 §34: refuse to associate with an upstream BSS that would
    require the radio to retune the AP - single-radio dual-mode is
    pinned to the AP's channel.

    Returns ``(ok, reason)``. Refusal reasons:

    * ``"no_match"`` - target SSID/BSSID not visible in the scan.
    * ``"cross_channel"`` - target visible but on a different channel.
    """
    candidates = [s for s in scan if s.ssid == target_ssid]
    if target_bssid:
        candidates = [s for s in candidates if s.bssid == target_bssid.lower()]
    if not candidates:
        return False, "no_match"
    if not any(s.channel == ap_channel for s in candidates):
        return False, "cross_channel"
    return True, None


# ── Layered egress check ────────────────────────────────────────


@dataclass(frozen=True)
class EgressProbe:
    """Result of the layered egress check after a successful associate.

    Plan 2 §STA bringup contract: a successful associate doesn't mean
    we have upstream egress. We probe in order: link → DHCP → DNS →
    HTTP. The first failed layer wins (no point reporting that DNS
    failed when DHCP never returned a lease).
    """

    link_up: bool
    dhcp_lease: bool
    dns_resolves: bool
    http_reachable: bool

    @property
    def ok(self) -> bool:
        return self.link_up and self.dhcp_lease and self.dns_resolves and self.http_reachable

    @property
    def first_failure(self) -> str | None:
        for label, value in (
            ("link", self.link_up),
            ("dhcp", self.dhcp_lease),
            ("dns", self.dns_resolves),
            ("http", self.http_reachable),
        ):
            if not value:
                return label
        return None


async def layered_egress_check(
    *,
    link_probe: Callable[[], Awaitable[bool]],
    dhcp_probe: Callable[[], Awaitable[bool]],
    dns_probe: Callable[[], Awaitable[bool]],
    http_probe: Callable[[], Awaitable[bool]],
) -> EgressProbe:
    """Run the four probes in order, short-circuiting on the first fail.

    Probes are injected so unit tests can drive them deterministically;
    the production wiring binds each to the appropriate
    ``ip``/``udhcpc``/``dig``/``curl`` shellout.
    """
    if not await link_probe():
        return EgressProbe(False, False, False, False)
    if not await dhcp_probe():
        return EgressProbe(True, False, False, False)
    if not await dns_probe():
        return EgressProbe(True, True, False, False)
    if not await http_probe():
        return EgressProbe(True, True, True, False)
    return EgressProbe(True, True, True, True)


# ── Owned-keyfile scope ────────────────────────────────────────


_OWNED_KEYFILE_PREFIX = "meeting-scribe-sta-"


def is_owned_keyfile(path: Path) -> bool:
    """Plan 2 §15: scan helper pre-parse owned-scope check is by
    filename/path only. Never read keyfile contents to decide ownership.
    """
    return path.name.startswith(_OWNED_KEYFILE_PREFIX)


def scan_owned_keyfiles(directory: Path) -> list[Path]:
    """Walk ``directory`` (typically /etc/NetworkManager/system-connections/)
    and return every file whose name starts with ``meeting-scribe-sta-``.
    Pure path-based filter; never reads file content.
    """
    if not directory.exists():
        return []
    return sorted(p for p in directory.iterdir() if p.is_file() and is_owned_keyfile(p))


def find_duplicate_uuids(keyfiles: Iterable[Path]) -> list[str]:
    """Plan 2 §16: duplicate DellDemo-STA UUIDs are a HARD failure on swap.

    Returns the list of UUIDs that appear in more than one keyfile.
    The keyfile parser here is the trivial INI-line scan (look for
    ``uuid=…``); this is enough for duplicate detection without
    pulling in configparser.
    """
    from meeting_scribe.server_support.privileged_read import read_text_privileged

    uuids: dict[str, int] = {}
    for path in keyfiles:
        # The NM keyfiles are 0600 root; the operator-run server needs the
        # sudo-cat fallback to read them, else duplicate-UUID detection silently
        # no-ops and the STA-swap guard never fires.
        text = read_text_privileged(str(path))
        if text is None:
            continue
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("uuid="):
                uuid = line.split("=", 1)[1].strip()
                uuids[uuid] = uuids.get(uuid, 0) + 1
                break
    return sorted([uuid for uuid, count in uuids.items() if count > 1])


# ── Posture predicate (used by firewall snapshot) ──────────────


def sta_iface_present() -> bool:
    """Plan 2 §A: ``sta_iface_present`` toggles MS_FWD/MS_POST egress
    isolation. Implemented as a /sys check so the firewall layer can
    consult the current state without coupling to NM's view.
    """
    return Path(f"/sys/class/net/{STA_IFACE}").exists()


# ── Async wrappers ─────────────────────────────────────────────


async def iw_scan(*, iface: str = STA_IFACE) -> list[ScanEntry]:
    """Run ``iw dev <iface> scan`` and return parsed entries.

    Empty list on error; the caller decides whether to retry.
    """
    proc = await _run(["iw", "dev", iface, "scan"])
    if proc.returncode != 0:
        return []
    return parse_iw_scan(proc.stdout)


async def sta_iface_ensure(*, phy: str = PHY_DEFAULT) -> bool:
    """Best-effort: create the ``wlan_sta`` virtual interface on
    ``phy`` if it doesn't already exist, and bring it up.

    ``iw phy ... interface add`` requires CAP_NET_ADMIN; we wrap it in
    sudo so the helper works whether invoked from the server process
    (already root) or from a user-shell CLI (sudo propagates the
    capability). The freshly-added interface is then brought
    ``up`` so subsequent scans actually have a usable netdev.

    Returns True iff the interface is present + up after the call.
    """
    if not sta_iface_present():
        proc = await _run(
            ["sudo", "iw", "phy", phy, "interface", "add", STA_IFACE, "type", "managed"]
        )
        if proc.returncode != 0:
            return False
    # New interfaces come up DOWN by default - bring it up so the
    # supplicant can scan + associate. Idempotent: ip link set up
    # on an already-up link is a no-op.
    await _run(["sudo", "ip", "link", "set", STA_IFACE, "up"])
    return sta_iface_present()


# ── Boot-time recovery decisions ──────────────────────────────


def boot_should_skip_sta() -> tuple[bool, str | None]:
    """Plan 2 §33: boot recovery fails closed on competing profiles
    or on the STA-DEGRADED marker.

    Returns ``(should_skip, reason)``. The lifespan task consults
    this before scheduling sta_connect.
    """
    if STA_DEGRADED_MARKER.exists():
        return True, "STA-DEGRADED marker present"
    if REPAIR_NEEDED_MARKER.exists():
        return True, "REPAIR-NEEDED marker present"
    return False, None
