"""Tests for `meeting_scribe.runtime.cert_check` and the per-device leaf
generation path in `cli/_common.py:_ensure_admin_tls_certs`.

Both halves of the v1.0 leaf-only TLS trust anchor are exercised:

  * `assert_cert_sans` - read-only sanity check; raises `CertConfigError` when
    a required SAN is missing, never mutates the cert path.
  * `_ensure_admin_tls_certs` - provisioning-time regenerator; produces a
    cert with `Subject CN=meeting-scribe/<appliance_id>`, SAN `IP:10.42.0.1`,
    and frozen appliance-id.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from meeting_scribe.runtime.cert_check import (
    CertConfigError,
    assert_cert_sans,
    get_leaf_fingerprint,
    get_subject_cn,
)


def _have_openssl() -> bool:
    return shutil.which("openssl") is not None


pytestmark = pytest.mark.skipif(
    not _have_openssl(),
    reason="openssl binary required for cert sanity tests",
)


def _gen_cert(
    tmp: Path,
    *,
    cn: str,
    san_arg: str | None,
) -> tuple[Path, Path]:
    """Helper: produce a self-signed cert+key pair under `tmp` matching the
    real production openssl invocation (sans the atomic-rename dance)."""
    cert = tmp / "cert.pem"
    key = tmp / "key.pem"
    # OpenSSL's -subj parser splits RDN on `/`, so escape any literal slash
    # in the CN value (matches the production helper in cli/_common.py).
    cn_escaped = cn.replace("/", r"\/")
    args = [
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-keyout",
        str(key),
        "-out",
        str(cert),
        "-days",
        "30",
        "-nodes",
        "-subj",
        f"/CN={cn_escaped}",
    ]
    if san_arg:
        args += [
            "-addext",
            f"subjectAltName = {san_arg}",
            "-addext",
            "basicConstraints = critical, CA:FALSE",
        ]
    subprocess.run(args, capture_output=True, text=True, check=True)
    return cert, key


def test_assert_cert_sans_missing_file_raises(tmp_path: Path) -> None:
    """Absent cert path → `CertConfigError` with remediation text."""
    with pytest.raises(CertConfigError) as exc_info:
        assert_cert_sans(
            tmp_path / "no-such.pem",
            required_ips={"10.42.0.1"},
        )
    assert "meeting-scribe setup" in str(exc_info.value)


def test_assert_cert_sans_legacy_cert_no_san_raises(tmp_path: Path) -> None:
    """Pre-cutover CN=meeting-scribe leaf with no SAN extension fails the
    sanity check - the runtime must abort startup so the operator regenerates.
    """
    cert, _ = _gen_cert(tmp_path, cn="meeting-scribe", san_arg=None)
    with pytest.raises(CertConfigError) as exc_info:
        assert_cert_sans(cert, required_ips={"10.42.0.1"})
    assert "missing IP SANs" in str(exc_info.value)
    assert "meeting-scribe setup" in str(exc_info.value)


def test_assert_cert_sans_v10_leaf_passes(tmp_path: Path) -> None:
    """v1.0-format leaf with the required AP IP SAN passes silently."""
    cert, _ = _gen_cert(
        tmp_path,
        cn="meeting-scribe/abc123",
        san_arg="IP:10.42.0.1",
    )
    # Should not raise.
    assert_cert_sans(cert, required_ips={"10.42.0.1"})


def test_assert_cert_sans_dns_san_required(tmp_path: Path) -> None:
    """A required DNS SAN that is not present triggers `missing DNS SANs`."""
    cert, _ = _gen_cert(
        tmp_path,
        cn="meeting-scribe/abc123",
        san_arg="IP:10.42.0.1",
    )
    with pytest.raises(CertConfigError) as exc_info:
        assert_cert_sans(
            cert,
            required_ips={"10.42.0.1"},
            required_dns={"meeting.local"},
        )
    assert "missing DNS SANs" in str(exc_info.value)


def test_get_leaf_fingerprint_format(tmp_path: Path) -> None:
    """Fingerprint output is lowercase hex, no colons, 64 chars."""
    cert, _ = _gen_cert(
        tmp_path,
        cn="meeting-scribe/abc123",
        san_arg="IP:10.42.0.1",
    )
    fp = get_leaf_fingerprint(cert)
    assert ":" not in fp
    assert fp.lower() == fp
    assert len(fp) == 64
    assert all(ch in "0123456789abcdef" for ch in fp)


def test_get_subject_cn_extracts_appliance_id(tmp_path: Path) -> None:
    """`get_subject_cn` returns the full CN string including the
    appliance-id suffix used by the bootstrap-page identity surface."""
    cert, _ = _gen_cert(
        tmp_path,
        cn="meeting-scribe/deadbeef00112233",
        san_arg="IP:10.42.0.1",
    )
    cn = get_subject_cn(cert)
    assert cn == "meeting-scribe/deadbeef00112233"


def test_ensure_admin_tls_certs_regenerates_legacy_cert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pre-cutover CN=meeting-scribe leaf without SAN is detected and
    rewritten with the appliance-id + IP SAN format.
    """
    fake_root = tmp_path
    (fake_root / "certs").mkdir()
    legacy_cert, legacy_key = _gen_cert(
        fake_root / "certs",
        cn="meeting-scribe",
        san_arg=None,
    )
    legacy_cert.rename(fake_root / "certs" / "cert.pem")
    legacy_key.rename(fake_root / "certs" / "key.pem")

    from meeting_scribe.cli import _common as common_mod

    monkeypatch.setattr(common_mod, "PROJECT_ROOT", fake_root)

    ok, detail = common_mod._ensure_admin_tls_certs()
    assert ok, detail
    assert "appliance_id=" in detail or "validated" in detail

    cert = fake_root / "certs" / "cert.pem"
    # New cert has the AP IP SAN.
    assert_cert_sans(cert, required_ips={"10.42.0.1"})
    # New cert's CN includes the appliance ID.
    cn = get_subject_cn(cert)
    assert cn.startswith("meeting-scribe/"), cn
    # The appliance-id file persists for re-runs.
    appliance_path = fake_root / "certs" / "appliance-id"
    assert appliance_path.exists()
    appliance_id = appliance_path.read_text().strip()
    assert cn == f"meeting-scribe/{appliance_id}"


def test_ensure_admin_tls_certs_key_is_group_readable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The minted key must be 0640, not 0600: the leaf is shared with the
    :4443 admin console (and the aidp console pod), which can run as a
    different user in the same group. A 0600 re-mint on 2026-07-08 left the
    admin console unable to load the key, so :4443 died at startup."""
    fake_root = tmp_path
    (fake_root / "certs").mkdir()

    from meeting_scribe.cli import _common as common_mod

    monkeypatch.setattr(common_mod, "PROJECT_ROOT", fake_root)
    ok, detail = common_mod._ensure_admin_tls_certs()
    assert ok, detail
    key = fake_root / "certs" / "key.pem"
    assert (key.stat().st_mode & 0o777) == 0o640


def test_ensure_admin_tls_certs_idempotent_when_valid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A v1.0-format leaf that already passes the SAN check is left alone
    (same fingerprint after a second `_ensure_admin_tls_certs`)."""
    fake_root = tmp_path
    (fake_root / "certs").mkdir()
    from meeting_scribe.cli import _common as common_mod

    monkeypatch.setattr(common_mod, "PROJECT_ROOT", fake_root)
    ok1, _ = common_mod._ensure_admin_tls_certs()
    assert ok1
    fp_before = get_leaf_fingerprint(fake_root / "certs" / "cert.pem")
    appliance_before = (fake_root / "certs" / "appliance-id").read_text().strip()

    ok2, _ = common_mod._ensure_admin_tls_certs()
    assert ok2
    fp_after = get_leaf_fingerprint(fake_root / "certs" / "cert.pem")
    appliance_after = (fake_root / "certs" / "appliance-id").read_text().strip()

    assert fp_before == fp_after, "cert was regenerated unnecessarily"
    assert appliance_before == appliance_after


def test_ensure_admin_tls_certs_appliance_id_persists_across_regen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the cert is regenerated (e.g. it expired) the appliance ID
    stays the same - operators on the laptop's known-list keep matching."""
    fake_root = tmp_path
    (fake_root / "certs").mkdir()
    from meeting_scribe.cli import _common as common_mod

    monkeypatch.setattr(common_mod, "PROJECT_ROOT", fake_root)

    ok, _ = common_mod._ensure_admin_tls_certs()
    assert ok
    appliance_first = (fake_root / "certs" / "appliance-id").read_text().strip()
    fp_first = get_leaf_fingerprint(fake_root / "certs" / "cert.pem")

    # Force regeneration by deleting the cert + key but keeping appliance-id.
    os.unlink(fake_root / "certs" / "cert.pem")
    os.unlink(fake_root / "certs" / "key.pem")

    ok2, _ = common_mod._ensure_admin_tls_certs()
    assert ok2
    appliance_second = (fake_root / "certs" / "appliance-id").read_text().strip()
    fp_second = get_leaf_fingerprint(fake_root / "certs" / "cert.pem")

    assert appliance_first == appliance_second, "appliance-id rotated unexpectedly"
    # Different fingerprint because RSA keys are fresh - confirms the cert
    # was actually regenerated rather than reused from a cache.
    assert fp_first != fp_second


_IP_ADDR_FIXTURE = """\
1: lo    inet 127.0.0.1/8 scope host lo
2: enP7s7    inet 192.168.1.168/24 brd 192.168.1.255 scope global enP7s7
3: wlP9s9    inet 10.42.0.1/24 brd 10.42.0.255 scope global wlP9s9
4: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0
5: flannel.1    inet 10.244.1.0/32 scope global flannel.1
6: cni0    inet 10.244.1.1/24 brd 10.244.1.255 scope global cni0
7: enP7s7    inet 169.254.1.1/16 scope link enP7s7
"""


def test_current_host_ipv4s_parses_and_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    """Folds the LAN + AP IPs into the SAN set while excluding loopback,
    link-local, and container/bridge interfaces (flannel/cni/docker) that no
    browser uses. This is what closes the blank-page-at-LAN-IP gap."""
    from meeting_scribe.cli import _common as common_mod

    class _R:
        stdout = _IP_ADDR_FIXTURE

    monkeypatch.setattr(common_mod.subprocess, "run", lambda *a, **k: _R())
    ips = common_mod._current_host_ipv4s()
    assert "192.168.1.168" in ips  # wired LAN (enP7s7) - the address that was blank
    assert "10.42.0.1" in ips  # AP
    assert "127.0.0.1" not in ips and "169.254.1.1" not in ips
    assert "172.17.0.1" not in ips and "10.244.1.0" not in ips and "10.244.1.1" not in ips


def test_current_host_ipv4s_excludes_wifi_uplink_and_warp(monkeypatch: pytest.MonkeyPatch) -> None:
    """The WiFi uplink (``wlan_sta``) and the WARP tunnel (``wgcf``) are EXCLUDED
    from the leaf SANs. Their DHCP/tunnel IPs churn on every network change and
    WARP toggle, and folding them in rotated the cert (a fresh random key, hence a
    new fingerprint) on each change - so every device that trusted the box got
    re-prompted. Regression guard for that cert churn."""
    from meeting_scribe.cli import _common as common_mod

    fixture = (
        "1: lo    inet 127.0.0.1/8 scope host lo\n"
        "2: enP7s7    inet 192.168.1.168/24 scope global enP7s7\n"  # wired LAN - KEEP
        "3: wlP9s9    inet 10.42.0.1/24 scope global wlP9s9\n"  # AP - KEEP
        "4: wlan_sta    inet 172.20.2.93/20 scope global wlan_sta\n"  # WiFi uplink - DROP
        "5: wgcf-profile    inet 172.16.0.2/32 scope global wgcf-profile\n"  # WARP - DROP
    )

    class _R:
        stdout = fixture

    monkeypatch.setattr(common_mod.subprocess, "run", lambda *a, **k: _R())
    ips = common_mod._current_host_ipv4s()
    assert "192.168.1.168" in ips  # wired LAN kept (LAN admin browses here)
    assert "10.42.0.1" in ips  # AP kept
    assert "172.20.2.93" not in ips  # hotel WiFi uplink IP excluded (the churn source)
    assert "172.16.0.2" not in ips  # WARP tunnel IP excluded


def test_current_host_ipv4s_best_effort_when_ip_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """If ``ip`` is unavailable the helper returns an empty set, so cert
    generation still produces the static SANs rather than crashing."""
    from meeting_scribe.cli import _common as common_mod

    def _boom(*_a, **_k):
        raise FileNotFoundError("ip")

    monkeypatch.setattr(common_mod.subprocess, "run", _boom)
    assert common_mod._current_host_ipv4s() == frozenset()


def test_ensure_admin_tls_certs_includes_all_host_ips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The generated leaf carries every current host IPv4 (not just the AP IP),
    so a LAN browser at the host's DHCP address gets a trusted page."""
    fake_root = tmp_path
    (fake_root / "certs").mkdir()
    from meeting_scribe.cli import _common as common_mod

    monkeypatch.setattr(common_mod, "PROJECT_ROOT", fake_root)
    monkeypatch.setattr(common_mod, "_current_host_ipv4s", lambda: frozenset({"192.168.1.168"}))
    ok, detail = common_mod._ensure_admin_tls_certs()
    assert ok, detail
    assert_cert_sans(fake_root / "certs" / "cert.pem", required_ips={"10.42.0.1", "192.168.1.168"})


def test_ensure_admin_tls_certs_regenerates_on_host_ip_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A DHCP reassignment (host-IP set changes) makes the on-disk leaf no
    longer cover the current address, so the startup check regenerates it. This
    is the C2 regeneration trigger: a stale cert can't silently outlive an IP
    change and reintroduce the blank page."""
    fake_root = tmp_path
    (fake_root / "certs").mkdir()
    from meeting_scribe.cli import _common as common_mod

    monkeypatch.setattr(common_mod, "PROJECT_ROOT", fake_root)
    monkeypatch.setattr(common_mod, "_current_host_ipv4s", lambda: frozenset({"192.168.1.50"}))
    ok1, _ = common_mod._ensure_admin_tls_certs()
    assert ok1
    fp_before = get_leaf_fingerprint(fake_root / "certs" / "cert.pem")

    # Simulate a DHCP reassignment.
    monkeypatch.setattr(common_mod, "_current_host_ipv4s", lambda: frozenset({"192.168.1.99"}))
    ok2, _ = common_mod._ensure_admin_tls_certs()
    assert ok2
    fp_after = get_leaf_fingerprint(fake_root / "certs" / "cert.pem")
    assert fp_before != fp_after, "cert must regenerate when the host-IP set drifts"
    assert_cert_sans(fake_root / "certs" / "cert.pem", required_ips={"192.168.1.99"})
