"""Single captive firewall posture - rule builder + apply + reconcile.

There is exactly one egress posture: admin-authenticated clients (in the
``ms-allowed-admins`` ipset) reach the WAN + SSH; everyone else is
local-only behind the captive portal. These tests pin:

* the INPUT allowlist (443/4443/80/53 + admin-gated SSH-22 + WAN denies)
* the FORWARD chain (AP↔AP isolation, admin AP→WAN ACCEPT, non-admin
  tcp/443 tcp-reset, AP→WAN DROP, WAN→AP return-only, trailing catch-all)
* the captive nat REDIRECT + per-WAN MASQUERADE
* FORWARD rules inserted via ``-I`` (above NM's nm-sh-fw chain)
* ip6tables FORWARD policy DROP + no v6 NAT
* reconcile idempotence

All subprocess interaction is mocked - these never touch the live host.
"""

from __future__ import annotations

import asyncio
import subprocess
from unittest.mock import MagicMock, patch

from meeting_scribe import wifi

# ─── Helpers ────────────────────────────────────────────────


def _mk_completed(rc: int = 0, stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr="")


def _captured_argvs(mock_run: MagicMock) -> list[list[str]]:
    out: list[list[str]] = []
    for c in mock_run.call_args_list:
        args = c[0][0] if c[0] else c[1].get("args", [])
        out.append(list(args))
    return out


def _rules_applied(mock_run: MagicMock, binary: str) -> list[list[str]]:
    """argvs that targeted ``sudo <binary> ...`` for rule application
    (excludes the ``-S`` listing reads done by ``_ms_fw_remove``)."""
    out: list[list[str]] = []
    for argv in _captured_argvs(mock_run):
        if len(argv) < 2 or argv[0] != "sudo" or argv[1] != binary:
            continue
        if "-S" in argv:
            continue
        out.append(argv)
    return out


_WANS = ("enP7s7", "wlan_sta")
_ADMIN_WANS = ("enP7s7",)


# ─── INPUT allowlist ──────────────────────────────────────────


class TestInputAllowlist:
    def test_returns_four_tuple(self) -> None:
        result = wifi._ms_fw_rules("wlP9s9")
        assert isinstance(result, tuple)
        assert len(result) == 4

    def test_base_input_ports(self) -> None:
        """Base AP-iface accepts: 443, 4443 (net-daemon admin page), 80
        (tcp) + 53 (udp), plus the admin-gated SSH-22. lo + conntrack are
        interface-agnostic accepts."""
        common, _, _, _ = wifi._ms_fw_rules("wlP9s9")
        ap_ports = [r[r.index("--dport") + 1] for r in common if "--dport" in r and "wlP9s9" in r]
        assert ap_ports == ["443", "80", "4443", "53", "22"]

    def test_4443_present(self) -> None:
        """The net-daemon admin HTTPS page (0.0.0.0:4443) must be reachable
        from the hotspot - regression for the 2026-05-28 lockout."""
        common, _, _, _ = wifi._ms_fw_rules("wlP9s9")
        assert any(
            "wlP9s9" in r and "--dport" in r and r[r.index("--dport") + 1] == "4443" for r in common
        )

    def test_admin_ssh_gated_on_ipset(self) -> None:
        common, _, _, _ = wifi._ms_fw_rules("wlP9s9")
        ssh = [
            r
            for r in common
            if "--dport" in r and r[r.index("--dport") + 1] == "22" and "wlP9s9" in r
        ]
        assert len(ssh) == 1
        assert ssh[0][ssh[0].index("--match-set") + 1] == "ms-allowed-admins"
        assert ssh[0][-1] == "ACCEPT"
        assert "ms-allowed-guests" not in ssh[0]

    def test_wlan_sta_input_dropped_except_ssh_and_4443_from_rfc1918(self) -> None:
        common, _, _, _ = wifi._ms_fw_rules(
            "wlP9s9", wan_ifaces=_WANS, wan_admin_allowed=_ADMIN_WANS
        )
        sta = [r for r in common if "wlan_sta" in r and "--dport" in r]
        # 80/443 stay DROPped on the STA upstream (no app exposure upstream).
        for port in ("80", "443"):
            rules = [r for r in sta if r[r.index("--dport") + 1] == port]
            assert len(rules) == 1 and rules[0][-1] == "DROP"
            assert "NEW" in rules[0]
        # :22 (SSH) and :4443 (the admin console = the authentication surface)
        # must load from any RFC1918 source on the STA LAN IP: the LAN is
        # trusted, so a LAN-side operator can SSH in and reach the auth surface
        # instead of being forced onto the hotspot (field findings 2026-06-12
        # for :4443, 2026-06-17 for LAN SSH). Non-private sources stay DROPped,
        # so neither surface is ever internet-exposed.
        for port in ("22", "4443"):
            sta_port = [r for r in sta if r[r.index("--dport") + 1] == port]
            accepts = [r for r in sta_port if r[-1] == "ACCEPT"]
            drops = [r for r in sta_port if r[-1] == "DROP"]
            assert sorted(r[r.index("-s") + 1] for r in accepts) == [
                "10.0.0.0/8",
                "172.16.0.0/12",
                "192.168.0.0/16",
            ]
            assert len(drops) == 1 and "-s" not in drops[0]  # catch-all for public sources
            # ACCEPTs must precede the DROP (rules apply via -A in list order).
            assert sta_port.index(drops[0]) == len(sta_port) - 1

    def test_enp7s7_input_admin_allowed(self) -> None:
        common, _, _, _ = wifi._ms_fw_rules(
            "wlP9s9", wan_ifaces=_WANS, wan_admin_allowed=_ADMIN_WANS
        )
        wired = [r for r in common if "enP7s7" in r and "--dport" in r]
        # 22/80/443/4443 all ACCEPTed on the trusted wired admin path so the
        # operator can reach SSH + the main app + the :4443 panel over LAN.
        assert sorted(r[r.index("--dport") + 1] for r in wired) == ["22", "443", "4443", "80"]
        for r in wired:
            assert r[-1] == "ACCEPT"

    def test_enp7s7_4443_admin_panel_reachable_over_wired_lan(self) -> None:
        """A5 regression: the :4443 net-daemon admin panel must be ACCEPTed
        on the wired admin path (it was previously only opened on the AP)."""
        common, _, _, _ = wifi._ms_fw_rules(
            "wlP9s9", wan_ifaces=_WANS, wan_admin_allowed=_ADMIN_WANS
        )
        wired_4443 = [
            r
            for r in common
            if "enP7s7" in r and "--dport" in r and r[r.index("--dport") + 1] == "4443"
        ]
        assert len(wired_4443) == 1
        assert wired_4443[0][-1] == "ACCEPT"


# ─── FORWARD chain ────────────────────────────────────────────


class TestForwardChain:
    def test_no_wan_catch_all_drop(self) -> None:
        """No uplink: AP↔AP DROP + AP→non-lo catch-all DROP, no leak.
        The captive REDIRECT is still present (it needs no WAN); no
        MASQUERADE since there's nothing to NAT out to."""
        _, _, forward, nat = wifi._ms_fw_rules("wlP9s9")
        assert [r for r in nat if "MASQUERADE" in r] == []
        assert [r for r in nat if "REDIRECT" in r]  # captive portal still works
        # AP↔AP isolation + AP→non-lo catch-all.
        assert any(
            r[:6] == ["-A", "FORWARD", "-i", "wlP9s9", "-o", "wlP9s9"] and r[-1] == "DROP"
            for r in forward
        )
        assert any(
            r[:5] == ["-A", "FORWARD", "-i", "wlP9s9", "!"] and r[-1] == "DROP" for r in forward
        )

    def test_admin_ap_to_wan_accept_ipset_gated(self) -> None:
        _, _, forward, _ = wifi._ms_fw_rules(
            "wlP9s9", wan_ifaces=_WANS, wan_admin_allowed=_ADMIN_WANS
        )
        ipset_accepts = [
            r
            for r in forward
            if "ACCEPT" in r
            and "ms-allowed-admins" in r
            and r[r.index("--match-set") + 2] == "src"
            and "-o" in r  # WAN egress only; the k3s hostPort accept has no -o
        ]
        assert len(ipset_accepts) == 2  # one per WAN

    def test_non_admin_tcp443_tcp_reset(self) -> None:
        _, _, forward, _ = wifi._ms_fw_rules(
            "wlP9s9", wan_ifaces=_WANS, wan_admin_allowed=_ADMIN_WANS
        )
        rejects = [r for r in forward if "REJECT" in r]
        assert len(rejects) == 2  # one per WAN
        for r in rejects:
            assert r[r.index("--dport") + 1] == "443"
            assert "!" in r and "ms-allowed-admins" in r
            assert r[r.index("--reject-with") + 1] == "tcp-reset"

    def test_ordering_accept_reject_drop(self) -> None:
        """AP→WAN order must be ACCEPT (admins) → REJECT (tcp/443) → DROP."""
        _, _, forward, _ = wifi._ms_fw_rules(
            "wlP9s9", wan_ifaces=_ADMIN_WANS, wan_admin_allowed=_ADMIN_WANS
        )
        ap_to_wan = [
            r[r.index("-j") + 1]
            for r in forward
            if "-i" in r
            and r[r.index("-i") + 1] == "wlP9s9"
            and "-o" in r
            and r[r.index("-o") + 1] == "enP7s7"
        ]
        assert ap_to_wan == ["ACCEPT", "REJECT", "DROP"]

    def test_masquerade_per_wan(self) -> None:
        _, _, _, nat = wifi._ms_fw_rules("wlP9s9", wan_ifaces=_WANS, wan_admin_allowed=_ADMIN_WANS)
        masq = [r for r in nat if "MASQUERADE" in r]
        assert sorted(r[r.index("-o") + 1] for r in masq) == ["enP7s7", "wlan_sta"]
        for r in nat:
            if "MASQUERADE" in r:
                assert r[:2] == ["-t", "nat"]

    def test_warp_mss_clamp_in_mangle(self) -> None:
        """Forwarded-TCP MSS is clamped to PMTU only on a WARP egress iface
        (wgcf MTU 1280), in the mangle table, ms-fw-tagged so the remover
        sweeps it. A normal 1500-MTU WAN gets no clamp."""
        _, _, _, nat = wifi._ms_fw_rules(
            "wlP9s9", wan_ifaces=("wgcf-profile", "enP7s7"), wan_admin_allowed=()
        )
        clamps = [r for r in nat if "TCPMSS" in r]
        assert len(clamps) == 1  # WARP iface only, not the wired WAN
        c = clamps[0]
        assert c[:4] == ["-t", "mangle", "-A", "FORWARD"]
        assert c[c.index("-i") + 1] == "wlP9s9"
        assert c[c.index("-o") + 1] == "wgcf-profile"
        assert "--clamp-mss-to-pmtu" in c
        assert "ms-fw" in c


# ─── Captive REDIRECT ─────────────────────────────────────────


class TestCaptiveRedirect:
    def test_redirect_unauthorized_http(self) -> None:
        _, _, _, nat = wifi._ms_fw_rules(
            "wlP9s9", wan_ifaces=_ADMIN_WANS, wan_admin_allowed=_ADMIN_WANS
        )
        redirects = [r for r in nat if "REDIRECT" in r]
        assert len(redirects) == 1
        r = redirects[0]
        assert r[:4] == ["-t", "nat", "-A", "PREROUTING"]
        assert "wlP9s9" in r and "80" in r
        assert "ms-allowed-admins" in r
        assert r.count("!") == 1  # admins only - guests stay in scope
        assert "ms-allowed-guests" not in r
        assert r[-2:] == ["--to-ports", "80"]


# ─── apply / sysctl / v6 ──────────────────────────────────────


class TestApply:
    @patch("meeting_scribe.wifi.subprocess.run")
    def test_apply_invokes_v4_and_v6(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed()
        wifi._apply_simple_firewall()
        bins = {
            tok
            for argv in _captured_argvs(mock_run)
            for tok in argv
            if tok in ("iptables", "ip6tables")
        }
        assert bins == {"iptables", "ip6tables"}

    @patch("meeting_scribe.wifi.subprocess.run")
    def test_apply_enables_v4_forward(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed()
        wifi._apply_simple_firewall("wlP9s9", wan_ifaces=_ADMIN_WANS, wan_admin_allowed=_ADMIN_WANS)
        tee_inputs = [
            c.kwargs.get("input")
            for c in mock_run.call_args_list
            if c.args and isinstance(c.args[0], list) and "tee" in c.args[0]
        ]
        assert any(
            inp and "net.ipv4.ip_forward = 1" in inp and "net.ipv6.conf.all.forwarding = 0" in inp
            for inp in tee_inputs
        )

    @patch("meeting_scribe.wifi.subprocess.run")
    def test_apply_inserts_forward_above_nm_shared(self, mock_run: MagicMock) -> None:
        """FORWARD rules use ``-I FORWARD <pos>`` (1..N) so they land above
        NM's nm-sh-fw chain; INPUT keeps ``-A``."""
        mock_run.return_value = _mk_completed()
        wifi._apply_simple_firewall("wlP9s9", wan_ifaces=_ADMIN_WANS, wan_admin_allowed=_ADMIN_WANS)
        v4 = _rules_applied(mock_run, "iptables")
        forward_argvs = [
            a for a in v4 if "FORWARD" in a and ("-t" not in a or a[a.index("-t") + 1] != "nat")
        ]
        assert forward_argvs
        positions = []
        for argv in forward_argvs:
            assert "-A" not in argv[:5]
            assert "-I" in argv[:5]
            positions.append(int(argv[argv.index("-I") + 2]))
        assert positions == list(range(1, len(positions) + 1))
        for argv in (a for a in v4 if "INPUT" in a):
            assert "-A" in argv[:5]

    @patch("meeting_scribe.wifi.subprocess.run")
    def test_apply_emits_masquerade(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed()
        wifi._apply_simple_firewall("wlP9s9", wan_ifaces=_WANS, wan_admin_allowed=_ADMIN_WANS)
        masq = [a for a in _rules_applied(mock_run, "iptables") if "MASQUERADE" in a]
        assert len(masq) == 2
        for argv in masq:
            assert argv[argv.index("-t") + 1] == "nat"

    @patch("meeting_scribe.wifi.subprocess.run")
    def test_apply_emits_warp_mss_clamp_and_sweeps_mangle(self, mock_run: MagicMock) -> None:
        """A WARP wan gets a mangle-FORWARD TCPMSS clamp applied, and the
        remover lists mangle/FORWARD so the clamp is swept on reapply."""
        mock_run.return_value = _mk_completed()
        wifi._apply_simple_firewall("wlP9s9", wan_ifaces=("wgcf-profile",), wan_admin_allowed=())
        applied = _rules_applied(mock_run, "iptables")
        clamps = [a for a in applied if "TCPMSS" in a]
        assert len(clamps) == 1
        assert clamps[0][clamps[0].index("-t") + 1] == "mangle"
        assert "--clamp-mss-to-pmtu" in clamps[0]
        # _ms_fw_remove must list mangle/FORWARD so the clamp is sweepable.
        mangle_lists = [
            a
            for a in _captured_argvs(mock_run)
            if a[:2] == ["sudo", "iptables"]
            and "-t" in a
            and a[a.index("-t") + 1] == "mangle"
            and "-S" in a
            and "FORWARD" in a
        ]
        assert mangle_lists

    @patch("meeting_scribe.wifi.subprocess.run")
    def test_apply_enforces_ip6tables_forward_drop(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed()
        wifi._apply_simple_firewall("wlP9s9", wan_ifaces=_WANS, wan_admin_allowed=_ADMIN_WANS)
        drops = [
            a
            for a in _captured_argvs(mock_run)
            if a[:2] == ["sudo", "ip6tables"] and "-P" in a and "DROP" in a
        ]
        assert drops and drops[0][-2:] == ["FORWARD", "DROP"]

    @patch("meeting_scribe.wifi.subprocess.run")
    def test_apply_no_v6_nat(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed()
        wifi._apply_simple_firewall("wlP9s9", wan_ifaces=_WANS, wan_admin_allowed=_ADMIN_WANS)
        for argv in _rules_applied(mock_run, "ip6tables"):
            assert "MASQUERADE" not in argv
            assert "POSTROUTING" not in argv or "-D" in argv


# ─── reconcile ────────────────────────────────────────────────


class TestReconcile:
    @patch("meeting_scribe.server_support.firewall_allowlist.ensure_sets")
    @patch("meeting_scribe.wifi.subprocess.run")
    def test_reconcile_idempotent_5x(self, mock_run: MagicMock, mock_ensure, monkeypatch) -> None:
        mock_run.return_value = _mk_completed()

        async def _ensure() -> bool:
            return True

        mock_ensure.side_effect = _ensure
        monkeypatch.setattr("meeting_scribe.wifi_sta.sta_iface_present", lambda: True)
        monkeypatch.setattr(
            "meeting_scribe.wifi.Path",
            type(
                "FakePath",
                (),
                {
                    "__init__": lambda self, p: setattr(self, "_p", p),
                    "exists": lambda self: True,
                },
            ),
        )

        snapshots: list[list[tuple[str, ...]]] = []
        for _ in range(5):
            mock_run.reset_mock()
            asyncio.run(wifi.reconcile_network_state())
            applied = sorted(
                tuple(argv)
                for argv in _captured_argvs(mock_run)
                if argv and argv[0] == "sudo" and "-S" not in argv
            )
            snapshots.append(applied)
        for i, snap in enumerate(snapshots[1:], start=1):
            assert snap == snapshots[0], f"snapshot {i} drifted"

    @patch("meeting_scribe.server_support.firewall_allowlist.ensure_sets")
    @patch("meeting_scribe.wifi._apply_simple_firewall")
    def test_reconcile_aborts_when_ipset_unavailable(
        self, mock_apply: MagicMock, mock_ensure, monkeypatch
    ) -> None:
        """If ensure_sets() fails, reconcile must NOT apply set rules."""

        async def _ensure() -> bool:
            return False

        mock_ensure.side_effect = _ensure
        monkeypatch.setattr("meeting_scribe.wifi_sta.sta_iface_present", lambda: False)
        asyncio.run(wifi.reconcile_network_state())
        mock_apply.assert_not_called()

    @patch("meeting_scribe.server_support.firewall_allowlist.ensure_sets")
    @patch("meeting_scribe.wifi._apply_simple_firewall")
    def test_reconcile_includes_warp_egress(
        self, mock_apply: MagicMock, mock_ensure, monkeypatch
    ) -> None:
        """The wgcf WARP iface is always a WAN egress so admin AP traffic
        MASQUERADEs out the tunnel when WARP captures the default route
        (otherwise admins authenticate but get no internet)."""

        async def _ensure() -> bool:
            return True

        mock_ensure.side_effect = _ensure
        monkeypatch.setattr("meeting_scribe.wifi_sta.sta_iface_present", lambda: False)
        asyncio.run(wifi.reconcile_network_state())
        mock_apply.assert_called_once()
        wan_ifaces = mock_apply.call_args.kwargs["wan_ifaces"]
        assert "wgcf-profile" in wan_ifaces
        # WARP is NOT admin-allowed (no inbound admin surface from the tunnel).
        for iface in wifi.WARP_IFACES:
            assert iface not in mock_apply.call_args.kwargs["wan_admin_allowed"]


class TestFwRemoveSweepsPrerouting:
    def test_chain_specs_includes_nat_prerouting(self) -> None:
        import inspect

        src = inspect.getsource(wifi._ms_fw_remove)
        assert '("nat", "PREROUTING")' in src


class TestMsFwPresent:
    @patch("meeting_scribe.wifi.subprocess.run")
    def test_present_requires_set_referencing_rule(self, mock_run: MagicMock) -> None:
        """A partial apply (plain INPUT rules but no set rule) reads as
        absent so the self-heal re-applies."""
        mock_run.return_value = _mk_completed(
            stdout="-A INPUT -i wlP9s9 -p tcp --dport 443 -m comment --comment ms-fw -j ACCEPT\n"
        )
        assert wifi._ms_fw_present() is False

    @patch("meeting_scribe.wifi.subprocess.run")
    def test_present_true_with_admin_set_rule(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _mk_completed(
            stdout=(
                "-A INPUT -i wlP9s9 -p tcp --dport 22 -m set --match-set "
                "ms-allowed-admins src -m comment --comment ms-fw -j ACCEPT\n"
            )
        )
        assert wifi._ms_fw_present() is True


class _FakeIptables:
    """In-memory iptables/ip6tables that actually tracks rule state.

    The plain ``mock_run.return_value = _mk_completed()`` used elsewhere
    makes every ``-S`` read return empty, so ``_ms_fw_remove`` never
    deletes anything and the accumulation failure mode (an incomplete
    remove leaving a duplicate block on the next apply) is invisible.
    This engine interprets ``-S`` / ``-A`` / ``-I`` / ``-D`` against real
    state so a reconcile has to find and delete the rules its previous
    pass installed, which is the property the live
    ``test_reconcile_idempotence_live`` checks on hardware.
    """

    def __init__(self) -> None:
        # (binary, table, chain) -> ordered rule specs (tokens after "-A CHAIN").
        self.rules: dict[tuple[str, str, str], list[str]] = {}

    def run(self, argv, **kwargs) -> subprocess.CompletedProcess:
        av = list(argv)
        if av and av[0] == "sudo":
            av = av[1:]
        if not av or av[0] not in ("iptables", "ip6tables"):
            # tee / mv / sysctl / ip6tables -P etc: succeed, no state.
            return _mk_completed()
        binary, rest = av[0], av[1:]
        table = "filter"
        if rest[:1] == ["-t"]:
            table, rest = rest[1], rest[2:]
        if not rest:
            return _mk_completed()
        verb = rest[0]
        if verb == "-S":
            chain = rest[1]
            specs = self.rules.get((binary, table, chain), [])
            body = "".join(f"-A {chain} {spec}\n" for spec in specs)
            return _mk_completed(stdout=body)
        if verb in ("-A", "-I", "-D"):
            chain = rest[1]
            lst = self.rules.setdefault((binary, table, chain), [])
            if verb == "-A":
                lst.append(" ".join(rest[2:]))
            elif verb == "-I":
                if len(rest) >= 3 and rest[2].isdigit():
                    lst.insert(int(rest[2]) - 1, " ".join(rest[3:]))
                else:
                    lst.insert(0, " ".join(rest[2:]))
            else:  # -D: delete first exact match, rc=1 if absent (like iptables)
                spec = " ".join(rest[2:])
                if spec in lst:
                    lst.remove(spec)
                else:
                    return _mk_completed(rc=1)
            return _mk_completed()
        # -P and anything else: no rule-state change.
        return _mk_completed()

    def dump(self, binary: str = "iptables") -> list[str]:
        """Sorted ``ms-fw`` rule lines, mirroring the live test's
        ``iptables-save | grep ms-fw | sort``."""
        lines: list[str] = []
        for (b, _table, chain), specs in self.rules.items():
            if b != binary:
                continue
            lines.extend(f"-A {chain} {spec}" for spec in specs if "ms-fw" in spec)
        return sorted(lines)


def _patch_reconcile_inputs(monkeypatch, *, wired: bool, sta: bool) -> None:
    monkeypatch.setattr("meeting_scribe.wifi_sta.sta_iface_present", lambda: sta)
    monkeypatch.setattr(
        "meeting_scribe.wifi.Path",
        type(
            "FakePath",
            (),
            {
                "__init__": lambda self, p: setattr(self, "_p", str(p)),
                "exists": lambda self: wired and self._p == "/sys/class/net/enP7s7",
            },
        ),
    )


class TestReconcileStateful:
    """Idempotence against real (in-memory) kernel state, so an incomplete
    ``_ms_fw_remove`` that duplicates rules on reapply is caught, unlike
    ``TestReconcile.test_reconcile_idempotent_5x`` which reads back empty."""

    @patch("meeting_scribe.server_support.firewall_allowlist.ensure_sets")
    @patch("meeting_scribe.wifi.subprocess.run")
    def test_reconcile_idempotent_5x_stateful(
        self, mock_run: MagicMock, mock_ensure, monkeypatch
    ) -> None:
        async def _ensure() -> bool:
            return True

        mock_ensure.side_effect = _ensure
        engine = _FakeIptables()
        mock_run.side_effect = engine.run
        # The failing box: wired emergency LAN + wlan_sta both present.
        _patch_reconcile_inputs(monkeypatch, wired=True, sta=True)

        snapshots: list[list[str]] = []
        for _ in range(5):
            asyncio.run(wifi.reconcile_network_state())
            snapshots.append(engine.dump("iptables"))

        assert snapshots[0], "expected ms-fw rules to be installed"
        for i, snap in enumerate(snapshots[1:], start=1):
            assert snap == snapshots[0], f"iptables state drifted at reconcile {i}"
        # No rule may appear twice: a duplicate is the accumulation bug.
        assert len(snapshots[-1]) == len(set(snapshots[-1])), "duplicate ms-fw rules present"

    @patch("meeting_scribe.server_support.firewall_allowlist.ensure_sets")
    @patch("meeting_scribe.wifi.subprocess.run")
    def test_reconcile_resets_stale_duplicate_block(
        self, mock_run: MagicMock, mock_ensure, monkeypatch
    ) -> None:
        """A reconcile must converge to the canonical single copy no matter
        what stale ``ms-fw`` rules preceded it (the remove-all-then-reapply
        contract), while leaving foreign rules untouched."""

        async def _ensure() -> bool:
            return True

        mock_ensure.side_effect = _ensure
        _patch_reconcile_inputs(monkeypatch, wired=True, sta=True)

        canonical = _FakeIptables()
        mock_run.side_effect = canonical.run
        asyncio.run(wifi.reconcile_network_state())
        want = canonical.dump("iptables")

        stale = _FakeIptables()
        foreign = "-A INPUT -i eth9 -j ACCEPT"  # not ours; must survive
        stale.rules[("iptables", "filter", "INPUT")] = [
            foreign,
            "-i wlP9s9 -p tcp --dport 443 -m comment --comment ms-fw -j ACCEPT",
            "-i wlP9s9 -p tcp --dport 443 -m comment --comment ms-fw -j ACCEPT",
            "-i wlP9s9 -p tcp --dport 80 -m comment --comment ms-fw -j ACCEPT",
        ]
        stale.rules[("iptables", "nat", "POSTROUTING")] = [
            "-s 10.42.0.0/24 -o wlan_sta -m comment --comment ms-fw -j MASQUERADE",
        ]
        mock_run.side_effect = stale.run
        asyncio.run(wifi.reconcile_network_state())

        assert stale.dump("iptables") == want, "reconcile did not reset to canonical ms-fw state"
        assert foreign in stale.rules[("iptables", "filter", "INPUT")], "foreign rule was clobbered"
