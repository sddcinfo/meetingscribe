"""iptables/ip6tables firewall + sysctl gateway rules for the WiFi AP.

Extracted from ``wifi.py`` to keep that module under the size ceiling.
Constants (``HOTSPOT_IPTABLES_COMMENT``, ``HOTSPOT_SUBNET_CIDR``,
``WIFI_IFACE``) are imported from ``wifi.py`` at module top; ``wifi.py``
re-exports the functions defined here at its bottom (cycle-safe
bottom-re-export pattern). ``subprocess`` is referenced directly - tests
patch ``meeting_scribe.wifi.subprocess.run``, which mutates the shared
``subprocess`` module object, so the patch intercepts here too.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

from meeting_scribe.server_support.firewall_allowlist import ADMIN_SET
from meeting_scribe.wifi import (
    AP_IP,
    HOTSPOT_IPTABLES_COMMENT,
    HOTSPOT_SUBNET_CIDR,
    WARP_IFACES,
    WIFI_IFACE,
)

# Log under wifi's namespace (not this module's) - these rules are part
# of the WiFi subsystem's operational surface and tests key caplog on
# ``meeting_scribe.wifi``.
logger = logging.getLogger("meeting_scribe.wifi")


_MS_FW_COMMENT = "ms-fw"

# k3s hostPort services admins may reach from the AP. The CNI's hostPort
# DNAT runs in nat PREROUTING, so by FORWARD time the packet's dst is the
# pod IP: an INPUT accept can never gate these, and matching the
# post-DNAT tuple would hardcode the pod CIDR. Match the conntrack
# ORIGINAL tuple instead (what the client actually dialed) and gate on
# the admins ipset, same posture as AP-side SSH.
# 4321 = the fleet wiki's nginx (`sddc repo wiki up`).
ADMIN_K3S_HOSTPORTS: tuple[str, ...] = ("4321",)


def _ms_fw_rules(
    ap_iface: str,
    *,
    wan_ifaces: tuple[str, ...] = (),
    wan_admin_allowed: tuple[str, ...] = (),
) -> tuple[list[list[str]], list[str], list[list[str]], list[list[str]]]:
    """Build the per-iface INPUT + FORWARD allowlist (single captive posture).

    There is exactly ONE egress posture: admin-authenticated clients
    (in the ``ms-allowed-admins`` ipset) reach the WAN + SSH + the k3s
    hostPort services in :data:`ADMIN_K3S_HOSTPORTS`; everyone else is
    local-only behind the captive portal. Same rules for
    setup-mode and operating-mode - the AP iface doesn't change between
    modes, only the SSID + auth do. Tagged with ``--comment ms-fw`` so
    removal is exact.

    Returns ``(input_accepts, input_drop_catchall, forward_rules,
    nat_post_rules)``. Callers append per-protocol ACCEPTs (icmp,
    DHCP) BETWEEN ``input_accepts`` and ``input_drop_catchall`` so the
    DROP always lands LAST.

    For each WAN in ``wan_ifaces``: AP→WAN is allowed only for the
    ``ms-allowed-admins`` ipset (others get tcp/443 ``tcp-reset`` +
    DROP), MASQUERADE is added, and new inbound on the WAN's 22/80/443
    is dropped unless the iface is in ``wan_admin_allowed`` (the wired
    ``enP7s7`` emergency admin path). Unauthorized AP tcp/80 is
    REDIRECT'd to the local captive sub-app. When ``wan_ifaces`` is
    empty (no uplink) the AP still gets a catch-all FORWARD DROP so
    nothing leaks.
    """
    # Returned tuple shape: (input_accepts, input_drop_catchall, forward_rules).
    # Caller appends per-protocol ACCEPTs (icmp, DHCP) BETWEEN
    # input_accepts and input_drop_catchall so the DROP always
    # lands LAST. Bug from the GB10 walkthrough - previously DROP
    # was inside common_input and the per-protocol appends
    # ended up unreachable.
    common_input = [
        # lo + conntrack accepts MUST be tagged with --comment ms-fw
        # so _ms_fw_remove can clean them on reload - otherwise they
        # accumulate across reapplies. Bug surfaced during the GB10
        # walkthrough (3 duplicate copies after the third apply).
        [
            "-A",
            "INPUT",
            "-i",
            "lo",
            "-m",
            "comment",
            "--comment",
            _MS_FW_COMMENT,
            "-j",
            "ACCEPT",
        ],
        [
            "-A",
            "INPUT",
            "-m",
            "conntrack",
            "--ctstate",
            "ESTABLISHED,RELATED",
            "-m",
            "comment",
            "--comment",
            _MS_FW_COMMENT,
            "-j",
            "ACCEPT",
        ],
        [
            "-A",
            "INPUT",
            "-i",
            ap_iface,
            "-p",
            "tcp",
            "--dport",
            "443",
            "-m",
            "comment",
            "--comment",
            _MS_FW_COMMENT,
            "-j",
            "ACCEPT",
        ],
        [
            "-A",
            "INPUT",
            "-i",
            ap_iface,
            "-p",
            "tcp",
            "--dport",
            "80",
            "-m",
            "comment",
            "--comment",
            _MS_FW_COMMENT,
            "-j",
            "ACCEPT",
        ],
        # Net-daemon admin HTTPS page binds 0.0.0.0:4443 - allow it on
        # the AP iface (open, like 443; the page has its own admin auth)
        # so the Settings → Network page is reachable from the hotspot.
        [
            "-A",
            "INPUT",
            "-i",
            ap_iface,
            "-p",
            "tcp",
            "--dport",
            "4443",
            "-m",
            "comment",
            "--comment",
            _MS_FW_COMMENT,
            "-j",
            "ACCEPT",
        ],
        [
            "-A",
            "INPUT",
            "-i",
            ap_iface,
            "-p",
            "udp",
            "--dport",
            "53",
            "-m",
            "comment",
            "--comment",
            _MS_FW_COMMENT,
            "-j",
            "ACCEPT",
        ],
    ]
    # AP-side SSH (admin-only). Allowed on the AP iface ONLY for source
    # IPs in the ``ms-allowed-admins`` ipset - guests fall through to
    # the catch-all DROP below. The ipset is populated by
    # ``POST /api/admin/authorize`` (see terminal/bootstrap.py
    # _captive_add_admin), so an admin must sign in via the captive
    # portal / wizard before SSH becomes reachable from the hotspot.
    common_input.append(
        [
            "-A",
            "INPUT",
            "-i",
            ap_iface,
            "-p",
            "tcp",
            "--dport",
            "22",
            "-m",
            "set",
            "--match-set",
            ADMIN_SET,
            "src",
            "-m",
            "comment",
            "--comment",
            _MS_FW_COMMENT,
            "-j",
            "ACCEPT",
        ]
    )
    drop_catchall = [
        "-A",
        "INPUT",
        "-i",
        ap_iface,
        "-m",
        "comment",
        "--comment",
        _MS_FW_COMMENT,
        "-j",
        "DROP",
    ]
    # ── FORWARD chain (single posture) ──
    # AP↔AP isolation; AP→WAN allowed ONLY for the ms-allowed-admins
    # ipset; non-admin tcp/443 to WAN gets tcp-reset (fail-fast); all
    # other AP→WAN dropped; WAN→AP only return traffic; MASQUERADE per
    # WAN. A trailing AP→non-lo catch-all DROP covers the no-uplink case
    # (and anything not matched above) so traffic never leaks.
    forward: list[list[str]] = []
    nat_post: list[list[str]] = []

    # AP↔AP isolation.
    forward.append(
        [
            "-A",
            "FORWARD",
            "-i",
            ap_iface,
            "-o",
            ap_iface,
            "-m",
            "comment",
            "--comment",
            _MS_FW_COMMENT,
            "-j",
            "DROP",
        ]
    )
    for wan in wan_ifaces:
        # AP → WAN: only admins (ms-allowed-admins ipset) reach upstream.
        forward.append(
            [
                "-A",
                "FORWARD",
                "-i",
                ap_iface,
                "-o",
                wan,
                "-m",
                "set",
                "--match-set",
                "ms-allowed-admins",
                "src",
                "-m",
                "conntrack",
                "--ctstate",
                "NEW,ESTABLISHED,RELATED",
                "-m",
                "comment",
                "--comment",
                _MS_FW_COMMENT,
                "-j",
                "ACCEPT",
            ]
        )
        # Fail-fast HTTPS for non-admins: tcp-reset so the browser shows
        # "connection refused" immediately instead of a ~30 s timeout;
        # the operator then notices the captive sheet / retries HTTP
        # (caught by the nat PREROUTING REDIRECT below).
        forward.append(
            [
                "-A",
                "FORWARD",
                "-i",
                ap_iface,
                "-o",
                wan,
                "-p",
                "tcp",
                "--dport",
                "443",
                "-m",
                "set",
                "!",
                "--match-set",
                "ms-allowed-admins",
                "src",
                "-m",
                "comment",
                "--comment",
                _MS_FW_COMMENT,
                "-j",
                "REJECT",
                "--reject-with",
                "tcp-reset",
            ]
        )
        # Default-deny AP→WAN for non-admins (belt-and-suspenders).
        forward.append(
            [
                "-A",
                "FORWARD",
                "-i",
                ap_iface,
                "-o",
                wan,
                "-m",
                "comment",
                "--comment",
                _MS_FW_COMMENT,
                "-j",
                "DROP",
            ]
        )
        # WAN → AP: only return traffic (established/related).
        forward.append(
            [
                "-A",
                "FORWARD",
                "-i",
                wan,
                "-o",
                ap_iface,
                "-m",
                "conntrack",
                "--ctstate",
                "ESTABLISHED,RELATED",
                "-m",
                "comment",
                "--comment",
                _MS_FW_COMMENT,
                "-j",
                "ACCEPT",
            ]
        )
        forward.append(
            [
                "-A",
                "FORWARD",
                "-i",
                wan,
                "-o",
                ap_iface,
                "-m",
                "comment",
                "--comment",
                _MS_FW_COMMENT,
                "-j",
                "DROP",
            ]
        )
        # MASQUERADE the AP subnet on egress to this WAN.
        nat_post.append(
            [
                "-t",
                "nat",
                "-A",
                "POSTROUTING",
                "-s",
                HOTSPOT_SUBNET_CIDR,
                "-o",
                wan,
                "-m",
                "comment",
                "--comment",
                _MS_FW_COMMENT,
                "-j",
                "MASQUERADE",
            ]
        )
        # Clamp forwarded-TCP MSS to the path MTU when egressing a WARP
        # tunnel. The wgcf WireGuard iface is MTU 1280, so a forwarded AP
        # client advertising a 1460 MSS would have large segments black-hole
        # on the tunnel (PMTU discovery often fails through a captive uplink).
        # mangle FORWARD runs before nat POSTROUTING, so the clamp lands on the
        # SYN before MASQUERADE. Carries its own ``-t mangle``; _ms_fw_remove
        # sweeps mangle/FORWARD so it stays idempotent. Scoped to WARP ifaces
        # (a 1500-MTU wired/STA WAN needs no clamp).
        if wan in WARP_IFACES:
            nat_post.append(
                [
                    "-t",
                    "mangle",
                    "-A",
                    "FORWARD",
                    "-i",
                    ap_iface,
                    "-o",
                    wan,
                    "-p",
                    "tcp",
                    "--tcp-flags",
                    "SYN,RST",
                    "SYN",
                    "-m",
                    "comment",
                    "--comment",
                    _MS_FW_COMMENT,
                    "-j",
                    "TCPMSS",
                    "--clamp-mss-to-pmtu",
                ]
            )

    # Admin-gated k3s hostPorts (see ADMIN_K3S_HOSTPORTS). Must precede
    # the trailing catch-all DROP; non-admins fall through to it.
    for hostport in ADMIN_K3S_HOSTPORTS:
        forward.append(
            [
                "-A",
                "FORWARD",
                "-i",
                ap_iface,
                "-p",
                "tcp",
                "-m",
                "conntrack",
                "--ctorigdst",
                AP_IP,
                "--ctorigdstport",
                hostport,
                "-m",
                "set",
                "--match-set",
                ADMIN_SET,
                "src",
                "-m",
                "comment",
                "--comment",
                _MS_FW_COMMENT,
                "-j",
                "ACCEPT",
            ]
        )

    # Trailing AP→non-lo catch-all DROP: covers the no-uplink case and
    # any AP egress not matched by a per-WAN rule above, so nothing
    # leaks regardless of routing.
    forward.append(
        [
            "-A",
            "FORWARD",
            "-i",
            ap_iface,
            "!",
            "-o",
            "lo",
            "-m",
            "comment",
            "--comment",
            _MS_FW_COMMENT,
            "-j",
            "DROP",
        ]
    )

    # Captive REDIRECT: AP-iface tcp/80 from anyone NOT in the admins
    # ipset goes to the local captive sub-app on port 80. Guests stay in
    # the REDIRECT so iOS' background probe (captive.apple.com:80) keeps
    # landing on our handler (``_is_captive_acked`` → Success for the
    # guest ipset → the iOS CNA blue Done tick after PIN entry).
    nat_post.append(
        [
            "-t",
            "nat",
            "-A",
            "PREROUTING",
            "-i",
            ap_iface,
            "-p",
            "tcp",
            "--dport",
            "80",
            "-m",
            "set",
            "!",
            "--match-set",
            "ms-allowed-admins",
            "src",
            "-m",
            "comment",
            "--comment",
            _MS_FW_COMMENT,
            "-j",
            "REDIRECT",
            "--to-ports",
            "80",
        ]
    )

    # WAN-side INPUT: for each WAN NOT in wan_admin_allowed, drop new
    # inbound TCP on 22/80/443 so those surfaces are unreachable from
    # upstream (conntrack ESTABLISHED,RELATED return traffic still flows
    # via the INPUT accepts near the top). Interfaces in wan_admin_allowed
    # (the wired enP7s7 emergency path) get an explicit ACCEPT.
    #
    # The :4443 admin console and :22 SSH must load from ANY RFC1918 source
    # on ANY uplink, including the WiFi-STA LAN IP. The console IS the
    # authentication surface (password + HMAC cookie); :22 is the operator /
    # remote-support login. The LAN is trusted, so dropping either leaves a
    # LAN-side operator locked out (field finding 2026-06-12: a customer's
    # laptop on the box's own LAN could not reach the :4443 remote-support
    # card; 2026-06-17: a net reconcile re-asserted the WAN drop and killed
    # LAN SSH on a WiFi-uplinked box). Both stay dropped for non-RFC1918
    # (internet-routable) peers, so neither surface is ever internet-exposed.
    rfc1918 = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    lan_trusted = ("22", "4443")
    for wan in wan_ifaces:
        admin_wan = wan in wan_admin_allowed
        for port in ("22", "80", "443", "4443"):
            if port in lan_trusted and not admin_wan:
                for src in rfc1918:
                    common_input.append(
                        [
                            "-A",
                            "INPUT",
                            "-i",
                            wan,
                            "-s",
                            src,
                            "-p",
                            "tcp",
                            "--dport",
                            port,
                            "-m",
                            "conntrack",
                            "--ctstate",
                            "NEW",
                            "-m",
                            "comment",
                            "--comment",
                            _MS_FW_COMMENT,
                            "-j",
                            "ACCEPT",
                        ]
                    )
            common_input.append(
                [
                    "-A",
                    "INPUT",
                    "-i",
                    wan,
                    "-p",
                    "tcp",
                    "--dport",
                    port,
                    "-m",
                    "conntrack",
                    "--ctstate",
                    "NEW",
                    "-m",
                    "comment",
                    "--comment",
                    _MS_FW_COMMENT,
                    "-j",
                    "ACCEPT" if admin_wan else "DROP",
                ]
            )

    return common_input, drop_catchall, forward, nat_post


def _ms_fw_remove(binary: str = "iptables") -> None:
    """Idempotent remove: delete every rule that carries ``--comment ms-fw``.

    Loops chains until no tagged rule remains. ``binary`` is
    ``iptables`` or ``ip6tables``; the rule format is identical.
    Also sweeps the ``nat`` table's ``POSTROUTING`` chain so MASQUERADE
    rules tagged ``ms-fw`` are removed cleanly on a posture flip, and the
    ``mangle`` table's ``FORWARD`` chain so the WARP TCPMSS clamp is
    removed on the same flip (it carries its own ``-t mangle``).
    """
    chain_specs: tuple[tuple[str | None, str], ...] = (
        (None, "INPUT"),
        (None, "FORWARD"),
        ("nat", "POSTROUTING"),
        # Phase H added captive REDIRECT in nat PREROUTING. Without
        # this sweep, a reconcile after a posture change duplicates
        # the rule each time it's re-emitted.
        ("nat", "PREROUTING"),
        # WARP forwarded-TCP MSS clamp lives in mangle FORWARD; sweep it
        # so a posture flip / WARP down does not leave a stale clamp.
        ("mangle", "FORWARD"),
    )
    for table, chain in chain_specs:
        if binary == "ip6tables" and table == "nat":
            # ip6tables nat is gated behind ip6t_nat; we don't emit v6
            # MASQUERADE rules in v1 (no v6 forwarding), so skip.
            continue
        # Cap must exceed the worst-case count of accumulated ms-fw rules in
        # one chain: a single rule is deleted per pass (the chain is re-read
        # each pass because deletion shifts indices). Too low a cap silently
        # leaves stale rules behind, e.g. an old buggy-order INPUT block
        # whose catch-all DROP then shadows the per-port ACCEPTs and breaks
        # all AP-client access (observed GB10 2026-06-16: 45 rules vs a 40
        # cap, so the flush could never converge).
        for _ in range(256):
            list_argv: list[str] = ["sudo", binary]
            if table:
                list_argv += ["-t", table]
            list_argv += ["-S", chain]
            try:
                proc = subprocess.run(  # noqa: S603
                    list_argv,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
            except FileNotFoundError, subprocess.TimeoutExpired, OSError:
                # Give up on THIS chain and move to the next, rather than
                # abandoning the whole sweep. A transient list timeout under
                # load used to ``return`` here, leaving rules un-removed while
                # the following apply appended a duplicate block on top (the
                # accumulation path behind the 45-rule INPUT chain above).
                break
            found = False
            for line in (proc.stdout or "").splitlines():
                if _MS_FW_COMMENT in line:
                    del_rule = line.replace(f"-A {chain}", f"-D {chain}", 1)
                    del_argv: list[str] = ["sudo", binary]
                    if table:
                        del_argv += ["-t", table]
                    del_argv += del_rule.split()
                    subprocess.run(  # noqa: S603
                        del_argv,
                        capture_output=True,
                        timeout=5,
                        check=False,
                    )
                    found = True
                    break
            if not found:
                break


def _ms_fw_present(binary: str = "iptables") -> bool:
    """Return True if our admin-gated ``ms-fw`` rules are live.

    Cheap presence probe used by the periodic reconcile to detect when
    an external actor (notably k3s/kube-proxy rebuilding iptables, or a
    table flush across the k3s cutover) has wiped our captive + egress
    rules out from under us.

    Checks the filter ``INPUT`` chain for the **set-referencing** SSH-22
    rule (it names both ``ms-fw`` and ``ms-allowed-admins``). Matching a
    set-referencing rule - rather than any ms-fw line - means a partial
    apply that failed because the ipset was missing (plain INPUT accepts
    present, set rules dropped) is correctly reported as unhealthy and
    self-healed, instead of looking fine off an unrelated INPUT rule.
    """
    argv = ["sudo", binary, "-S", "INPUT"]
    try:
        proc = subprocess.run(  # noqa: S603
            argv,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except FileNotFoundError, subprocess.TimeoutExpired, OSError:
        # Can't probe - assume present so we don't thrash re-applying
        # on a box where iptables is transiently unavailable.
        return True
    return any(
        _MS_FW_COMMENT in line and ADMIN_SET in line for line in (proc.stdout or "").splitlines()
    )


_SYSCTL_GATEWAY_CONF = Path("/etc/sysctl.d/99-meeting-scribe-gateway.conf")


def _write_sysctl_conf() -> None:
    """Persist the IPv4-forward sysctl for the single captive posture.

    Admin-gated WAN egress needs IPv4 forwarding on (the per-IP gating
    happens at the FORWARD/PREROUTING chain level, not the sysctl).
    v6 forwarding stays off (v1 scope). The file lives under
    ``/etc/sysctl.d/`` so it survives reboot; ``sysctl -p`` runs after
    the write to apply immediately.
    """
    body = (
        "# Managed by meeting-scribe (wifi.py reconcile_network_state)\n"
        "# v1 scope: IPv4 forwarding only; v6 stays off.\n"
        "net.ipv4.ip_forward = 1\n"
        "net.ipv6.conf.all.forwarding = 0\n"
    )
    try:
        tmp = _SYSCTL_GATEWAY_CONF.with_suffix(_SYSCTL_GATEWAY_CONF.suffix + ".tmp")
        subprocess.run(  # noqa: S603
            ["sudo", "tee", str(tmp)],  # noqa: S607
            input=body,
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        subprocess.run(  # noqa: S603
            ["sudo", "mv", str(tmp), str(_SYSCTL_GATEWAY_CONF)],  # noqa: S607
            capture_output=True,
            timeout=5,
            check=False,
        )
        subprocess.run(  # noqa: S603
            ["sudo", "sysctl", "-p", str(_SYSCTL_GATEWAY_CONF)],  # noqa: S607
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("write sysctl conf failed: %s", exc)


def _enforce_ip6tables_forward_drop() -> None:
    """Set ``ip6tables -P FORWARD DROP`` so no v6 packet is ever forwarded.

    Idempotent - re-applying when already DROP is a no-op.
    """
    try:
        subprocess.run(
            ["sudo", "ip6tables", "-P", "FORWARD", "DROP"],  # noqa: S607
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("ip6tables FORWARD policy DROP failed: %s", exc)


def _run_fw_rule(binary: str, cmd: list[str], *, idx: int, kind: str) -> None:
    """Apply one iptables rule, logging loudly on failure.

    The single posture is ipset-gated, so a non-zero rc on a
    set-referencing rule (it names ``ms-allowed-admins``) means admins
    just lost WAN/SSH - surface that at ERROR so the operator/log sees
    it, rather than the old silent ``check=False``. Other rule failures
    stay at WARNING.
    """
    set_rule = ADMIN_SET in cmd
    try:
        proc = subprocess.run(  # noqa: S603
            ["sudo", binary] + cmd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        log = logger.error if set_rule else logger.warning
        log("%s %s %d raised: %s", binary, kind, idx, exc)
        return
    if proc.returncode != 0:
        log = logger.error if set_rule else logger.warning
        log(
            "%s %s %d failed rc=%d stderr=%s%s",
            binary,
            kind,
            idx,
            proc.returncode,
            (proc.stderr or "").strip()[:200],
            " (ipset-gated rule - admins may lose WAN/SSH)" if set_rule else "",
        )


def _apply_simple_firewall(
    ap_iface: str = WIFI_IFACE,
    *,
    wan_ifaces: tuple[str, ...] = (),
    wan_admin_allowed: tuple[str, ...] = (),
) -> None:
    """Apply the single captive posture: dual-stack INPUT + FORWARD + NAT.

    There is one posture (admin-ipset → WAN + SSH; everyone else
    local-only behind the captive portal). For each ``wan_ifaces`` entry
    this allows admin AP↔WAN forwarding, adds MASQUERADE, inserts WAN-side
    INPUT denies for 22/80/443 (ACCEPT for ``wan_admin_allowed``), and a
    captive REDIRECT for non-admin AP tcp/80. Always sets
    ``net.ipv4.ip_forward=1`` and ``ip6tables -P FORWARD DROP``.

    Because the posture is ipset-gated, the ``ms-allowed-admins`` /
    ``ms-allowed-guests`` sets MUST exist before applying - callers
    (``reconcile_network_state`` / the self-heal) ``ensure_sets()`` first
    and abort if that fails, so set-referencing rules never silently fail
    to install.

    Always idempotent - removes ALL ``ms-fw``-tagged rules first.
    """
    _write_sysctl_conf()

    for binary in ("iptables", "ip6tables"):
        _ms_fw_remove(binary)
        v4 = binary == "iptables"
        # v6 never gets WAN-iface rules in v1 because the STA profile
        # has ``ipv6.method=disabled`` and we leave the wired iface's
        # v6 stack untouched. Pass empty wan_ifaces to the v6 builder.
        if v4:
            common_input, drop_catchall, forward, nat_post = _ms_fw_rules(
                ap_iface,
                wan_ifaces=wan_ifaces,
                wan_admin_allowed=wan_admin_allowed,
            )
        else:
            common_input, drop_catchall, forward, nat_post = _ms_fw_rules(
                ap_iface,
                wan_ifaces=(),
                wan_admin_allowed=(),
            )
            # The captive ipsets are IPv4-only (``hash:ip``). ip6tables
            # cannot reference them, so drop any set-matching rule from
            # the v6 ruleset (e.g. the admin-gated SSH-22 INPUT rule).
            # The AP is IPv4-only (ipv6.method=disabled), so there's no
            # v6 admin-SSH surface to gate anyway.
            common_input = [r for r in common_input if "--match-set" not in r]
            forward = [r for r in forward if "--match-set" not in r]
            nat_post = [r for r in nat_post if "--match-set" not in r]
        rules: list[list[str]] = []
        rules.extend(common_input)
        # Per-protocol ACCEPTs go BEFORE the catch-all DROP.
        rules.append(
            [
                "-A",
                "INPUT",
                "-i",
                ap_iface,
                "-p",
                "icmp" if v4 else "ipv6-icmp",
                "-m",
                "comment",
                "--comment",
                _MS_FW_COMMENT,
                "-j",
                "ACCEPT",
            ]
        )
        # DHCP server side - v4 listens on 67, v6 on 547. Harmless
        # if the AP iface has no v6 addressing (Phase G keeps
        # ipv6.method=disabled on the AP profile).
        if v4:
            rules.append(
                [
                    "-A",
                    "INPUT",
                    "-i",
                    ap_iface,
                    "-p",
                    "udp",
                    "--dport",
                    "67",
                    "-m",
                    "comment",
                    "--comment",
                    _MS_FW_COMMENT,
                    "-j",
                    "ACCEPT",
                ]
            )
        else:
            rules.append(
                [
                    "-A",
                    "INPUT",
                    "-i",
                    ap_iface,
                    "-p",
                    "udp",
                    "--dport",
                    "547",
                    "-m",
                    "comment",
                    "--comment",
                    _MS_FW_COMMENT,
                    "-j",
                    "ACCEPT",
                ]
            )
        # Catch-all DROP comes LAST in the INPUT block so every
        # ACCEPT above gets a chance to match first.
        rules.append(drop_catchall)
        # Append FORWARD rules.
        rules.extend(forward)
        # INPUT rules apply via -A (append) so they end up in the EXACT
        # order listed: per-port ACCEPTs first, catch-all DROP last
        # (2026-05-05 fix - using -I 1 reversed the block).
        #
        # FORWARD rules need a different strategy: NetworkManager's
        # ``ipv4.method=shared`` adds an ``nm-sh-fw-<iface>`` jump at the
        # top of FORWARD that unconditionally ACCEPTs the AP subnet,
        # which would bypass our captive ipset gate entirely (Phase H
        # GB10 walkthrough 2026-05-13: phone got internet immediately
        # after auth flush because NM's chain matched first). So we
        # convert ``-A FORWARD`` to ``-I FORWARD <pos>`` and track an
        # explicit position counter - pos=1 for the first FORWARD rule,
        # 2 for the second, etc. This puts our entire ms-fw FORWARD
        # block at the head of the chain, above ``nm-sh-fw-*``, while
        # preserving the relative order the rule generator emits.
        forward_pos = 0
        for idx, rule in enumerate(rules, start=1):
            cmd = list(rule)
            if len(cmd) >= 2 and cmd[0] == "-A" and cmd[1] == "FORWARD":
                forward_pos += 1
                cmd = ["-I", "FORWARD", str(forward_pos)] + cmd[2:]
            _run_fw_rule(binary, cmd, idx=idx, kind="rule")
        # NAT POSTROUTING / PREROUTING rules (v4 only - no NAT66 in v1).
        if v4 and nat_post:
            for idx, rule in enumerate(nat_post, start=1):
                _run_fw_rule(binary, list(rule), idx=idx, kind="nat rule")

    # v6 FORWARD policy DROP - a steady-state invariant; no-op when the
    # policy is already DROP.
    _enforce_ip6tables_forward_drop()
    logger.info(
        "ms-fw applied on %s (wan_ifaces=%s wan_admin_allowed=%s)",
        ap_iface,
        wan_ifaces,
        wan_admin_allowed,
    )


def _remove_firewall() -> None:
    """Remove all firewall rules tagged with our iptables comment."""
    for chain in ("INPUT", "FORWARD"):
        for _ in range(20):
            try:
                result = subprocess.run(  # noqa: S603
                    ["sudo", "iptables", "-S", chain],  # noqa: S607
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
            except FileNotFoundError, subprocess.TimeoutExpired, OSError:
                break
            found = False
            for line in (result.stdout or "").splitlines():
                if HOTSPOT_IPTABLES_COMMENT in line:
                    del_rule = line.replace(f"-A {chain}", f"-D {chain}", 1)
                    subprocess.run(  # noqa: S603
                        ["sudo", "iptables"] + del_rule.split(),
                        capture_output=True,
                        timeout=5,
                        check=False,
                    )
                    found = True
                    break
            if not found:
                break

    # NAT PREROUTING
    for _ in range(20):
        try:
            result = subprocess.run(
                ["sudo", "iptables", "-t", "nat", "-S", "PREROUTING"],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except FileNotFoundError, subprocess.TimeoutExpired, OSError:
            break
        found = False
        for line in (result.stdout or "").splitlines():
            if HOTSPOT_IPTABLES_COMMENT in line:
                del_rule = line.replace("-A PREROUTING", "-D PREROUTING", 1)
                subprocess.run(  # noqa: S603
                    ["sudo", "iptables", "-t", "nat"] + del_rule.split(),
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                found = True
                break
        if not found:
            break
    logger.info("Hotspot firewall removed")
