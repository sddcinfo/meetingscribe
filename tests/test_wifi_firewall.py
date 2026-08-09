"""Unit tests for wifi_firewall: the rendered iptables/nft rule sets (B1).

The rule builder ``_ms_fw_rules`` is pure (returns argv lists), so these
assert the security-critical invariants of the single captive posture without
touching the host: every rule is tagged for exact removal, admin egress is
ipset-gated, non-admins are dropped/REDIRECTed, MASQUERADE is per-WAN, and the
no-uplink case still has a catch-all DROP. ``_ms_fw_present`` is exercised with
a mocked ``subprocess``.
"""

from __future__ import annotations

import subprocess

# Import via the top ``wifi`` module, not ``wifi_firewall`` directly: the two
# form a bottom-re-export cycle, and ``wifi`` is the entry point that resolves
# it (and the one whose ``subprocess`` the helpers reference).
from meeting_scribe import wifi as wifi_firewall
from meeting_scribe.server_support.firewall_allowlist import ADMIN_SET

_COMMENT = wifi_firewall._MS_FW_COMMENT


def _flatten(rules: list[list[str]]) -> list[str]:
    return [tok for rule in rules for tok in rule]


def test_every_rule_is_comment_tagged() -> None:
    """Exact-removal invariant: no rule may lack the ms-fw comment, or a
    reload would leave it orphaned (the GB10 walkthrough duplicate-rule bug)."""
    inp, drop, fwd, nat = wifi_firewall._ms_fw_rules(
        "ap0", wan_ifaces=("wan0",), wan_admin_allowed=()
    )
    for rule in [*inp, drop, *fwd, *nat]:
        assert _COMMENT in rule, f"untagged rule would orphan on reload: {rule}"


def test_input_accepts_core_services() -> None:
    inp, _drop, _fwd, _nat = wifi_firewall._ms_fw_rules("ap0")
    flat = [" ".join(r) for r in inp]
    # loopback + conntrack return + the admin HTTPS UI + DNS.
    assert any("-i lo" in r and "ACCEPT" in r for r in flat)
    assert any("ESTABLISHED,RELATED" in r and "ACCEPT" in r for r in flat)
    assert any("--dport 443" in r and "-i ap0" in r for r in flat)
    assert any("--dport 53" in r and "-i ap0" in r for r in flat)
    # AP-side SSH is ipset-gated to admins, never open.
    ssh = [r for r in inp if "22" in r]
    assert ssh, "no AP ssh rule rendered"
    assert all(ADMIN_SET in r and "--match-set" in r for r in ssh)


def test_drop_catchall_is_last_and_targets_ap() -> None:
    _inp, drop, _fwd, _nat = wifi_firewall._ms_fw_rules("ap0")
    assert "INPUT" in drop and "ap0" in drop and "DROP" in drop


def test_no_wan_still_has_forward_catchall_drop() -> None:
    _inp, _drop, fwd, nat = wifi_firewall._ms_fw_rules("ap0", wan_ifaces=())
    # No uplink: no MASQUERADE (the captive REDIRECT in PREROUTING may remain).
    assert "MASQUERADE" not in _flatten(nat)
    flat = [" ".join(r) for r in fwd]
    # AP<->AP isolation + the trailing catch-all DROP so nothing leaks.
    assert any("-i ap0 -o ap0" in r and "DROP" in r for r in flat)
    assert any("-i ap0" in r and "! -o lo" in r and "DROP" in r for r in flat)


def test_wan_adds_masquerade_and_admin_gated_egress() -> None:
    _inp, _drop, fwd, nat = wifi_firewall._ms_fw_rules("ap0", wan_ifaces=("wan0",))
    nat_flat = _flatten(nat)
    assert "MASQUERADE" in nat_flat
    assert "wan0" in nat_flat
    # Admin egress is ipset-gated; the REDIRECT/reset path covers non-admins.
    fwd_flat = _flatten(fwd)
    assert ADMIN_SET in fwd_flat
    assert "REDIRECT" in nat_flat  # captive PREROUTING for non-admin tcp/80


def test_wan_admin_allowed_flips_inbound_drop_to_accept() -> None:
    """An iface in wan_admin_allowed (the wired emergency path) accepts inbound
    22/80/443. Otherwise 80/443 are dropped outright, while :22 and :4443 keep
    an RFC1918 ACCEPT (the LAN is trusted) ahead of the catch-all DROP."""
    denied_inp, *_ = wifi_firewall._ms_fw_rules("ap0", wan_ifaces=("wan0",), wan_admin_allowed=())
    allowed_inp, *_ = wifi_firewall._ms_fw_rules(
        "ap0", wan_ifaces=("wan0",), wan_admin_allowed=("wan0",)
    )

    def _catchall_verb(rules: list[list[str]], dport: str) -> str | None:
        # The port rule with no -s source scope (applies to every source).
        for r in rules:
            if "wan0" in r and "--dport" in r and dport in r and "-s" not in r:
                return r[-1]  # the -j target
        return None

    def _has_rfc1918_accept(rules: list[list[str]], dport: str) -> bool:
        return any(
            "wan0" in r and "--dport" in r and dport in r and "-s" in r and r[-1] == "ACCEPT"
            for r in rules
        )

    # Non-admin WAN: 80/443 dropped outright; 22 keeps a catch-all DROP for
    # untrusted peers but carves out an ACCEPT for RFC1918 (LAN) sources, the
    # same treatment :4443 gets, so LAN SSH survives a firewall reconcile.
    assert _catchall_verb(denied_inp, "443") == "DROP"
    assert _catchall_verb(denied_inp, "22") == "DROP"
    assert _has_rfc1918_accept(denied_inp, "22")
    assert _has_rfc1918_accept(denied_inp, "4443")
    # An admin WAN accepts 22 for every source (no carve-out needed).
    assert _catchall_verb(allowed_inp, "22") == "ACCEPT"


def test_k3s_hostport_forward_is_admin_gated() -> None:
    """The wiki hostPort (4321) is reachable from the AP only for admins.

    hostPort DNAT rewrites the packet's dst in PREROUTING, so the accept
    must live in FORWARD keyed on the conntrack ORIGINAL tuple, gated on
    the admins ipset, and land ahead of the trailing catch-all DROP (a
    rule below the DROP can never match)."""
    _inp, _drop, fwd, _nat = wifi_firewall._ms_fw_rules("ap0")
    flat = [" ".join(r) for r in fwd]
    hostports = [r for r in flat if "--ctorigdstport" in r]
    assert {p for p in wifi_firewall.ADMIN_K3S_HOSTPORTS} == {
        r.split("--ctorigdstport ")[1].split()[0] for r in hostports
    }
    assert all(ADMIN_SET in r and "ACCEPT" in r and "-i ap0" in r for r in hostports)
    drop_idx = flat.index(next(r for r in flat if "! -o lo" in r and "DROP" in r))
    assert all(flat.index(r) < drop_idx for r in hostports)


def test_rules_are_deterministic() -> None:
    """Pure function: re-render is byte-identical (idempotent re-apply safe)."""
    a = wifi_firewall._ms_fw_rules("ap0", wan_ifaces=("wan0", "wan1"))
    b = wifi_firewall._ms_fw_rules("ap0", wan_ifaces=("wan0", "wan1"))
    assert a == b


def test_masquerade_one_per_wan() -> None:
    _i, _d, _f, nat = wifi_firewall._ms_fw_rules("ap0", wan_ifaces=("wan0", "wan1"))
    masq = [r for r in nat if "MASQUERADE" in r]
    assert {r[r.index("-o") + 1] for r in masq} == {"wan0", "wan1"}


# ── subprocess-backed probes ─────────────────────────────────────


def test_ms_fw_present_true_on_set_referencing_rule(monkeypatch) -> None:
    # The probe matches the SSH-22 rule that names BOTH the comment and the
    # admins ipset, so a partial apply (comment present, set rule dropped)
    # still reports unhealthy.
    line = f"-A INPUT -i ap0 -p tcp --dport 22 --match-set {ADMIN_SET} src --comment {_COMMENT}\n"

    def fake_run(cmd, **kw):  # type: ignore[no-untyped-def]
        return subprocess.CompletedProcess(cmd, 0, stdout=line, stderr="")

    monkeypatch.setattr(wifi_firewall.subprocess, "run", fake_run)
    assert wifi_firewall._ms_fw_present("iptables") is True


def test_ms_fw_present_false_when_only_comment_no_set(monkeypatch) -> None:
    # Comment present but no ipset reference: partial apply, report unhealthy.
    def fake_run(cmd, **kw):  # type: ignore[no-untyped-def]
        return subprocess.CompletedProcess(
            cmd, 0, stdout=f"-A INPUT --comment {_COMMENT}\n", stderr=""
        )

    monkeypatch.setattr(wifi_firewall.subprocess, "run", fake_run)
    assert wifi_firewall._ms_fw_present("iptables") is False


def test_ms_fw_present_assumes_present_on_probe_error(monkeypatch) -> None:
    # Can't probe -> assume present so the reconcile doesn't thrash re-applying.
    def boom(cmd, **kw):  # type: ignore[no-untyped-def]
        raise FileNotFoundError("iptables not installed")

    monkeypatch.setattr(wifi_firewall.subprocess, "run", boom)
    assert wifi_firewall._ms_fw_present("iptables") is True
