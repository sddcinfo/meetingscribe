"""AP bring-up orchestration (``_bring_up_ap``), extracted from ``wifi.py``.

This is the long unlocked bring-up path the public ``wifi_up`` / ``wifi_switch``
entry points compose. It is not unit-patched directly (the unit tests target
the individual nmcli/firewall/captive helpers it calls), so it imports those
helpers by value from ``wifi.py`` - keeping the orchestration body byte-for-byte
identical to the original. ``wifi.py`` re-exports ``_bring_up_ap`` at its bottom
(cycle-safe bottom-re-export pattern).
"""

from __future__ import annotations

import asyncio
import logging
import subprocess

import meeting_scribe.wifi as _w

# Import each helper from its SOURCE module, not via ``wifi``'s bottom
# re-export. ``wifi_lifecycle`` is itself imported at the BOTTOM of
# ``wifi.py``, so a ``from meeting_scribe.wifi import <helper>`` here would
# resolve against a still-initializing ``wifi`` module; pulling from the
# defining modules avoids that partial-init cycle. Plain constants +
# ``WifiConfig`` + the two ``wifi``-defined helpers below are safe because
# they are bound well before the bottom re-export runs.
from meeting_scribe.server_support.regdomain import (
    _current_regdomain,
    _ensure_regdomain,
    _ensure_regdomain_persistent,
)
from meeting_scribe.wifi import (
    _AP_ACTIVATION_POLL_INTERVAL,
    _AP_ACTIVATION_WAIT_SECONDS,
    _NMCLI_CON_DOWN_TIMEOUT,
    _NMCLI_CON_MODIFY_TIMEOUT,
    _NMCLI_CON_UP_TIMEOUT,
    AP_CON_NAME,
    AP_IP,
    WIFI_IFACE,
    WifiConfig,
    _scrub_netplan_ap_yaml,
)
from meeting_scribe.wifi_ap_state import (
    _SPLAT_RADIO_FLAG,
    _nmcli_ap_is_active,
    _nmcli_connection_exists,
    _nmcli_read_live_ap_credentials,
    _run_nmcli_sync,
    _splat_owns_radio,
    _sweep_foreign_profiles_on_ap_iface,
    _write_hotspot_state_sync,
)
from meeting_scribe.wifi_captive import (
    _setup_captive_portal,
    _teardown_captive_portal,
)

logger = logging.getLogger("meeting_scribe.wifi")


def _ap_iface_has_gateway_ip() -> bool:
    """True iff the AP interface actually carries the shared gateway IP (``AP_IP``).

    Synchronous (runs in an executor). NM can report a ``ipv4.method=shared`` AP
    profile as ``activated`` while never applying ``10.42.0.1`` to the interface
    (observed after an autoconnect pre-activation race on boot): the radio is up
    and dnsmasq leases addresses, but clients have NO reachable gateway, so they
    associate and get a lease yet cannot reach the captive, ``:443`` or ``:4443``.
    The idempotent fast-path must not treat that half-up state as "already up".
    Best-effort: any probe failure returns False so the caller does the safe thing
    (a full bring-up that re-applies the address).
    """
    try:
        proc = subprocess.run(  # noqa: S603
            ["ip", "-4", "-o", "addr", "show", "dev", WIFI_IFACE],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return False
    if proc.returncode != 0:
        return False
    return f"{AP_IP}/" in proc.stdout


def _ensure_ap_autoconnect_disabled() -> None:
    """Idempotently force ``DellDemo-AP`` to autoconnect=no, priority 0.

    Synchronous (runs in an executor). The daemon owns AP bring-up, so NM must
    not auto-activate the saved profile before the daemon runs. Modifying only
    ``connection.autoconnect`` does not deactivate a live AP, so this never
    bounces the radio. No-op when the profile is absent (a fresh ``con add``
    sets autoconnect=no directly) or already disabled.
    """
    show = _run_nmcli_sync(
        [
            "-t",
            "-f",
            "connection.autoconnect,connection.autoconnect-priority",
            "con",
            "show",
            AP_CON_NAME,
        ],
        timeout=5,
    )
    if show.returncode != 0:
        return  # profile absent or nmcli busy; con add/modify will set it
    fields: dict[str, str] = {}
    for line in show.stdout.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            fields[k.strip()] = v.strip()
    autoconn = fields.get("connection.autoconnect", "")
    prio = fields.get("connection.autoconnect-priority", "")
    if autoconn == "no" and prio in ("0", ""):
        return  # already daemon-owned
    res = _run_nmcli_sync(
        [
            "con",
            "modify",
            AP_CON_NAME,
            "connection.autoconnect",
            "no",
            "connection.autoconnect-priority",
            "0",
        ],
        timeout=_NMCLI_CON_MODIFY_TIMEOUT,
    )
    if res.returncode == 0:
        logger.info("AP autoconnect disabled (daemon-owned activation; was %r)", autoconn)
    else:
        logger.warning("could not disable AP autoconnect: %s", res.stderr.strip()[:200])


async def _bring_up_ap(cfg: WifiConfig) -> None:
    """Bring up the WiFi AP with the given config. NOT locked - caller holds lock.

    Steps:
      0. **Idempotent fast-path** - if the AP is already active AND
         the live nmcli profile matches the requested ``cfg`` (ssid,
         channel, band, security class), return immediately. This
         prevents the AP from dropping on every server restart when
         nothing has actually changed. The contract: the AP may
         ONLY drop when:
           * the operator explicitly requested it via ``wifi_down``;
           * ``wifi_switch`` is retuning channel to match an STA
             uplink (the single allowed bounce).
         Anything else - server restart, lifespan-replay,
         operator-triggered "wifi up" that's actually a no-op -
         MUST leave the radio alone.
      1. Ensure regdomain (persistent + runtime)
      2. Captive portal: setup for meeting, teardown for admin
      3. Create/modify NM AP profile with WPA3-SAE, PMF required
      4. nmcli con up, poll for activation
      5. Apply mode-appropriate firewall
      6. Write state file with mode
    """
    loop = asyncio.get_event_loop()

    # ── Radio mutual-exclusivity: stand down if splatfarm owns the shared MT7925 ──
    # splatfarm-field-ap.service sets this flag while it holds wlP9s9 for field capture.
    # Bringing up DellDemo-AP here would steal the radio mid-capture (the regression that
    # kept killing field sync). Skip entirely; the next bring-up after the flag clears works.
    if _splat_owns_radio():
        logger.info(
            "splat owns the radio (%s present) - NOT bringing up DellDemo-AP", _SPLAT_RADIO_FLAG
        )
        return

    # ── Daemon-owned activation: force autoconnect=no on the AP profile ──
    # The daemon brings the AP up itself (boot_reconcile). If the saved NM
    # profile is autoconnect=yes, NM pre-activates it on the next boot - landing
    # on a stale/kernel channel BEFORE the daemon runs - and the daemon's drift
    # check then bounces it, flapping the AP and kicking early clients. Disable
    # autoconnect idempotently here. Modifying ``connection.autoconnect`` does NOT
    # deactivate a live AP, so this is safe even on the idempotent fast-path below
    # and migrates already-deployed (autoconnect=yes) boxes. No-op when absent.
    await loop.run_in_executor(None, _ensure_ap_autoconnect_disabled)

    # ── Step 0: idempotent fast-path ───────────────────────────
    # Read the live AP state. If it matches cfg, return immediately.
    # bypass_cache: the caller (net-daemon reconcile) may fire a repair
    # off a stale/transient False in the 5-30 s TTL cache; a cached miss
    # here would drop a HEALTHY AP straight into a full modify + con-up
    # bounce. This runs under _wifi_lock, so a fresh post-lock probe is
    # race-safe. Costs one nmcli round-trip + one credentials read; cheap
    # vs. the multi-second AP bounce the rest of this function inflicts.
    try:
        if await loop.run_in_executor(None, lambda: _nmcli_ap_is_active(bypass_cache=True)):
            live_creds = await loop.run_in_executor(None, _nmcli_read_live_ap_credentials)
            live_band_channel = await loop.run_in_executor(
                None,
                lambda: _run_nmcli_sync(
                    [
                        "-t",
                        "-f",
                        "802-11-wireless.band,802-11-wireless.channel,"
                        "802-11-wireless-security.key-mgmt",
                        "con",
                        "show",
                        AP_CON_NAME,
                    ],
                    timeout=5,
                ),
            )
            if live_creds and live_band_channel.returncode == 0:
                live_ssid, _live_psk = live_creds
                live_fields: dict[str, str] = {}
                for line in live_band_channel.stdout.splitlines():
                    if ":" in line:
                        k, _, v = line.partition(":")
                        live_fields[k.strip()] = v.strip()
                live_band = live_fields.get("802-11-wireless.band", "")
                live_channel_raw = live_fields.get("802-11-wireless.channel", "")
                try:
                    live_channel = int(live_channel_raw) if live_channel_raw else None
                except ValueError:
                    live_channel = None
                # Security must match too, or a drifted profile survives forever:
                # nmcli profiles live outside every wiped/upgraded directory. The
                # open admin AP is created WITHOUT a wireless-security section
                # (the fresh-add below omits wifi-sec args entirely), so open
                # expects an EMPTY key-mgmt; sae expects "sae". A leftover SAE
                # profile when open is desired (or vice versa) falls through to
                # the full bring-up, which delete-recreates it.
                expected_key_mgmt = "" if cfg.security == "open" else "sae"
                live_key_mgmt = live_fields.get("802-11-wireless-security.key-mgmt", "")
                if live_key_mgmt != expected_key_mgmt:
                    logger.info(
                        "AP profile security drift (live key-mgmt=%r, expected %r) - "
                        "falling through to full bring-up to recreate the profile.",
                        live_key_mgmt,
                        expected_key_mgmt,
                    )
                if (
                    live_ssid == cfg.ssid
                    and live_band == cfg.band
                    and live_channel == cfg.channel
                    and live_key_mgmt == expected_key_mgmt
                ):
                    # ssid/band/channel match, but a "matching" radio is NOT
                    # enough: NM can report a method=shared AP as ``activated``
                    # without ever applying the gateway IP (the autoconnect
                    # pre-activation race on boot left ``10.42.0.1`` off the
                    # interface, so clients leased addresses but reached nothing).
                    # Only treat it as a true no-op when the gateway IP is present;
                    # otherwise fall through to the full bring-up that re-applies it.
                    if await loop.run_in_executor(None, _ap_iface_has_gateway_ip):
                        logger.info(
                            "AP already up with matching config "
                            "(ssid=%s band=%s channel=%d) - skipping bring-up "
                            "(idempotent no-op; the radio is NOT bounced).",
                            cfg.ssid,
                            cfg.band,
                            cfg.channel,
                        )
                        # The radio is exactly what was asked for, so do NOT bounce
                        # it (no firewall re-apply, no AP drop). But DO refresh the
                        # derived hotspot state cache before returning: it may be
                        # absent or stale (e.g. the AP was brought up by ``wifi up``
                        # before this server process started, as on a fresh provision,
                        # or a restart replayed lifespan). Without it
                        # ``/api/meeting/wifi`` 503s "Hotspot not active" even though
                        # the AP is live. This write only reads nmcli + writes a JSON
                        # file, so it honours the no-radio-bounce contract.
                        await loop.run_in_executor(
                            None, lambda: _write_hotspot_state_sync(mode=cfg.mode)
                        )
                        return
                    logger.warning(
                        "AP active with matching ssid/band/channel but the shared "
                        "gateway IP %s is MISSING from %s (NM activated the profile "
                        "without applying ipv4.method=shared, e.g. an autoconnect "
                        "pre-activation race) - forcing a full bring-up to restore "
                        "the gateway so clients can actually reach the AP.",
                        AP_IP,
                        WIFI_IFACE,
                    )
                    # fall through to the bring-up below (do NOT return)
                logger.info(
                    "AP active but config drift detected: "
                    "live=(ssid=%r band=%r ch=%s)  desired=(ssid=%r band=%r ch=%d) - "
                    "will bring up (this is the allowed AP-bounce path).",
                    live_ssid,
                    live_band,
                    live_channel,
                    cfg.ssid,
                    cfg.band,
                    cfg.channel,
                )
    except Exception as exc:
        logger.warning(
            "_bring_up_ap idempotent-check raised %s - falling through to "
            "full bring-up to avoid leaving the AP in a bad state",
            exc,
        )

    # ── Step 0.5: defensive AP-iface hijack sweep ──────────────────
    # If a foreign NM connection has claimed ``wlP9s9`` (typically a
    # stray ``nmcli dev wifi connect`` that landed on the AP iface),
    # hostapd will never start - the kernel can only hold the wiphy
    # in one mode. Sweep them out before we try anything else.
    deleted_foreign = await loop.run_in_executor(None, _sweep_foreign_profiles_on_ap_iface)
    if deleted_foreign:
        logger.info(
            "Cleared %d foreign NM connection(s) from %s before AP bring-up: %s",
            len(deleted_foreign),
            WIFI_IFACE,
            ", ".join(repr(n) for n in deleted_foreign),
        )

    # Step 1: regdomain. Best-effort - the kernel may override our `iw
    # reg set` if STA is associated and the upstream AP broadcasts a
    # country IE. We log the divergence but proceed; the kernel
    # enforces correct regulatory rules at TX time regardless of which
    # block (`global` vs `phy#0`) reports the value.
    await loop.run_in_executor(None, _ensure_regdomain_persistent)
    if not await loop.run_in_executor(None, _ensure_regdomain):
        live = _current_regdomain()
        logger.warning(
            "regdomain divergence: target=%s, live=%r - kernel will enforce "
            "the live regdomain's rules for AP TX power. Common cause: STA "
            "is associated and the upstream AP's country IE override is "
            "applying. Proceeding.",
            cfg.regdomain,
            live,
        )
    else:
        logger.info("regdomain verified: %s", _current_regdomain())

    # Step 2: captive portal. Two layers - dnsmasq wildcard DNS
    # (``address=/#/<ap_ip>``) so every hostname the client looks up
    # resolves to the AP, plus DHCP option 114 (RFC 8910) so the OS
    # captive sheet auto-pops the portal URL at lease time.
    #
    # Required whenever the AP wants unauthorized clients trapped on
    # the local sign-in page:
    # * "admin" - Phase H captive-gateway. Without wildcard DNS,
    # the phone resolves real upstream IPs, tries
    # tcp/443, hits our FORWARD REJECT, and sees
    # nothing load (no captive sheet ever pops
    # because the probe to ``captive.apple.com``
    # also gets reset). Bug surfaced 2026-05-13.
    #
    # Single posture: admin mode is always captive-gated.
    needs_captive_dns = cfg.mode == "admin"
    if needs_captive_dns:
        await loop.run_in_executor(None, _setup_captive_portal, cfg.ap_ip)
        logger.info(
            "captive portal configured (probe DNS + DHCP 114) for mode=%s",
            cfg.mode,
        )
    else:
        await loop.run_in_executor(None, _teardown_captive_portal)
        logger.info("captive portal cleared (mode=%s)", cfg.mode)

    # Step 3: create or modify NM profile. ``security`` controls
    # whether wifi-sec.* arguments are emitted at all - open APs use
    # an empty key-mgmt and skip the PSK entirely. The transition mode
    # (``sae-transition``) drops PMF to ``optional`` so WPA2-PSK
    # clients can still associate.
    sec_args: list[str] = []
    if cfg.security == "open":
        # "Open" first-touch on modern phones uses OWE
        # (Opportunistic Wireless Encryption, RFC 8110): phones
        # connect with no password prompt (looks like an open AP),
        # but the link is DH-encrypted and the 4-way handshake
        # authorizes the station so traffic actually flows. iOS
        # 13+, Android 10+, macOS Big Sur+, Win 11+ all support it.
        #
        # Why not truly-open (key-mgmt=none): NetworkManager treats
        # key-mgmt=none as legacy-WEP and demands a wep-key. There
        # is no clean way through NM to produce a no-security AP.
        # Even when NM accepts the profile, wpa_supplicant's
        # AP-mode authenticator runs the EAPOL framework against
        # the station, deauths the client after 1s, and starts an
        # endless EAP-Identity retransmit. Confirmed on the
        # MT7925 / wpa_supplicant 2.10 / NM 1.46 stack of the
        # customer GB10 (2026-05-05).
        #
        # OWE goes through the same association+handshake path the
        # WPA3-SAE admin/meeting modes already exercise, so we
        # inherit the known-working radio behavior. Without "owe-tm"
        # transition mode, phones older than ~2019 will not see
        # this AP - acceptable for v1.0 (operator-provisioned
        # appliance ships with a recent phone for setup).
        sec_args = [
            "wifi-sec.key-mgmt",
            "owe",
            "wifi-sec.pmf",
            "required",
            "wifi-sec.proto",
            "",
            "wifi-sec.pairwise",
            "",
            "wifi-sec.group",
            "",
            "wifi-sec.psk",
            "",
            "wifi-sec.auth-alg",
            "",
            "wifi-sec.wep-key0",
            "",
            "wifi-sec.wep-key1",
            "",
            "wifi-sec.wep-key2",
            "",
            "wifi-sec.wep-key3",
            "",
        ]
    else:
        sec_args = [
            "wifi-sec.key-mgmt",
            "sae",
            "wifi-sec.pmf",
            "required",
            "wifi-sec.proto",
            "rsn",
            "wifi-sec.pairwise",
            "ccmp",
            "wifi-sec.group",
            "ccmp",
            "wifi-sec.psk",
            cfg.password,
        ]

    exists = await loop.run_in_executor(None, _nmcli_connection_exists)
    # Open AP transitions: an existing WPA3-SAE profile carries
    # ``802-11-wireless-security.*`` properties that nmcli refuses
    # to "modify away" cleanly (we tried setting them to empty;
    # nmcli responds with "key-mgmt: property is missing"). The
    # bulletproof path is to DELETE the profile and re-add it
    # fresh without any wifi-sec args at all. Bug surfaced on the
    # 2026-05-05 GB10 walkthrough.
    if exists and cfg.security == "open":
        await loop.run_in_executor(
            None,
            lambda: _run_nmcli_sync(
                ["con", "delete", AP_CON_NAME],
                timeout=_NMCLI_CON_DOWN_TIMEOUT,
            ),
        )
        # Also nuke any netplan-mirrored YAML entries - NM dumps
        # every connection it manages into /etc/netplan/90-NM-*.yaml
        # for next-boot rendering, and the stale AP YAML from a
        # previous incompatible mode (SAE pmf=required + open
        # key-mgmt=none) makes NM choke at next start with
        # "supplicant-timeout". Self-heal here so an in-place
        # security-mode rotation always lands on a clean state.
        await loop.run_in_executor(None, _scrub_netplan_ap_yaml)
        exists = False
    if exists:
        proc = await loop.run_in_executor(
            None,
            lambda: _run_nmcli_sync(
                [
                    "con",
                    "modify",
                    AP_CON_NAME,
                    "wifi.ssid",
                    cfg.ssid,
                    "wifi.band",
                    cfg.band,
                    "wifi.channel",
                    str(cfg.channel),
                    *sec_args,
                ],
                timeout=_NMCLI_CON_MODIFY_TIMEOUT,
            ),
        )
        if proc.returncode != 0:
            # Phase H+ contract: a failed modify is fatal. Previously
            # we warned + continued, which let the wifi up CLI claim
            # success even though the NM profile still carried the
            # OLD security args (the DellDemo-AP setup-mode rotation
            # hit this on 2026-05-05 - pmf=required from prior SAE
            # config blocked the open-mode key-mgmt change). Raise
            # so the caller surfaces the error to the operator.
            raise RuntimeError(
                f"nmcli con modify failed (rc={proc.returncode}): {proc.stderr.strip()[:300]}"
            )
        logger.info("NM profile updated: ssid=%s security=%s", cfg.ssid, cfg.security)
    else:
        # Fresh add. For open mode we omit wifi-sec args entirely
        # so nmcli doesn't auto-populate a stub security section.
        add_sec_args: list[str] = [] if cfg.security == "open" else sec_args
        proc = await loop.run_in_executor(
            None,
            lambda: _run_nmcli_sync(
                [
                    "con",
                    "add",
                    "type",
                    "wifi",
                    "ifname",
                    WIFI_IFACE,
                    "con-name",
                    AP_CON_NAME,
                    "autoconnect",
                    "no",
                    "connection.autoconnect-priority",
                    "0",
                    "ssid",
                    cfg.ssid,
                    "wifi.mode",
                    "ap",
                    "wifi.band",
                    cfg.band,
                    "wifi.channel",
                    str(cfg.channel),
                    "ipv4.method",
                    "shared",
                    "ipv6.method",
                    "shared",
                    *add_sec_args,
                ],
                timeout=_NMCLI_CON_MODIFY_TIMEOUT,
            ),
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"nmcli con add failed (rc={proc.returncode}): {proc.stderr.strip()[:200]}"
            )
        logger.info("NM profile created: ssid=%s security=%s", cfg.ssid, cfg.security)

    # Step 4: bring up the AP
    if await loop.run_in_executor(None, _nmcli_ap_is_active):
        await loop.run_in_executor(
            None,
            lambda: _run_nmcli_sync(["con", "down", AP_CON_NAME], timeout=_NMCLI_CON_DOWN_TIMEOUT),
        )
        # Driver beat between an existing-profile down and the
        # subsequent up; tests monkeypatch this to 0 via the
        # constant.
        await asyncio.sleep(_w._AP_BOUNCE_DRIVER_SETTLE_S)

    up_proc = await loop.run_in_executor(
        None,
        lambda: _run_nmcli_sync(["con", "up", AP_CON_NAME], timeout=_NMCLI_CON_UP_TIMEOUT),
    )
    if up_proc.returncode != 0:
        logger.warning(
            "nmcli con up returned rc=%d (stderr=%s) - waiting for NM auto-retry",
            up_proc.returncode,
            up_proc.stderr.strip()[:120] or "<empty>",
        )

    # Poll for activation. One fixed ceiling - the AP is non-DFS only
    # (``build_config`` rejects DFS channels), so there is no CAC wait.
    wait_s = _AP_ACTIVATION_WAIT_SECONDS
    active = False
    deadline = asyncio.get_event_loop().time() + wait_s
    while asyncio.get_event_loop().time() < deadline:
        if await loop.run_in_executor(None, _nmcli_ap_is_active):
            active = True
            break
        await asyncio.sleep(_AP_ACTIVATION_POLL_INTERVAL)

    if not active:
        raise RuntimeError(f"AP did not become active within {wait_s}s")
    logger.info("AP active (WPA3-SAE, PMF required)")

    # Step 5: apply firewall. Route through reconcile_network_state so
    # the ipsets are ensured and the single captive posture is applied
    # for the current interface state.
    await _w.reconcile_network_state()

    # Step 6: write state file
    await loop.run_in_executor(None, lambda: _write_hotspot_state_sync(mode=cfg.mode))
    logger.info("hotspot state written: mode=%s ssid=%s", cfg.mode, cfg.ssid)
