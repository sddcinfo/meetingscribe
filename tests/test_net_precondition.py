"""``preflight --mode=net-precondition`` - daemon's narrow Phase 0.

The network daemon (`meeting-scribe-net.service`) MUST be free of any
docker/k3s/compose dependency at boot time - that decoupling is the
whole point of splitting it out from the main service. This test pins
the contract: the net-precondition gate only checks for FS marker
absence + the WiFi binary toolchain, and returns in well under 2 s.
"""

from __future__ import annotations

import shutil

import pytest

from meeting_scribe import preflight as pf


@pytest.fixture(autouse=True)
def _scribe_owns_radio(monkeypatch):
    """Default every test to 'meeting-scribe owns the radio' (no splatfarm
    claim) so the suite is deterministic even on a box currently in splatfarm
    mode (where ``/run/splatfarm/radio-claimed`` exists). The stand-down tests
    override this explicitly."""
    from meeting_scribe import radio_claim

    monkeypatch.setattr(radio_claim, "splat_owns_radio", lambda: False)


def _mk_ctx(tmp_path):
    return pf.CheckContext(
        repo_root=tmp_path,
        env_file=tmp_path / ".env",
        deadline=0.0,
    )


def test_net_precondition_checks_list_is_narrow() -> None:
    """The check list must EXCLUDE docker/compose probes. If anyone adds
    one later (well-meant copy-paste from PHASE_0_CHECKS), this test
    fires and they re-read the docstring."""
    names = [c.__name__ for c in pf.NET_PRECONDITION_CHECKS]
    assert "_check_no_boot_blocker" in names
    assert "_check_net_required_binaries" in names
    # Hard-stop: docker / compose / k3s probes MUST NOT be here.
    assert "_check_required_binaries" not in names, (
        "main-service binary check requires docker/k3s; daemon must use "
        "_check_net_required_binaries instead"
    )
    assert "_check_compose_file_parses" not in names
    assert "_check_docker_daemon" not in names


def test_net_required_binaries_finds_nmcli_iw_ip(tmp_path) -> None:
    """Happy path: when all the WiFi tools are on PATH, check passes."""
    ctx = _mk_ctx(tmp_path)
    # On the dev / CI box all five are present.
    result = pf._check_net_required_binaries(ctx)
    if any(shutil.which(b) is None for b in ("nmcli", "iw", "ip", "sudo", "systemctl")):
        pytest.skip("net binaries not all present in this environment")
    assert result.passed is True, f"unexpected fail: {result.detail}"
    assert "nmcli" in result.detail
    assert "iw" in result.detail


def test_net_required_binaries_reports_missing(tmp_path, monkeypatch) -> None:
    """Sad path: when nmcli is missing, the check fails with a clear
    message listing the missing binaries."""
    ctx = _mk_ctx(tmp_path)
    # Stub which() to claim nmcli + iw are missing.
    real_which = shutil.which

    def _fake_which(name: str):
        if name in ("nmcli", "iw"):
            return None
        return real_which(name)

    monkeypatch.setattr(pf.shutil, "which", _fake_which)
    result = pf._check_net_required_binaries(ctx)
    assert result.passed is False
    assert "nmcli" in result.detail
    assert "iw" in result.detail


def test_cmd_net_precondition_returns_exit_ok_on_green(
    tmp_path, monkeypatch, appliance_profile
) -> None:
    """End-to-end: cmd_net_precondition runs the narrow check list and
    returns EXIT_OK when everything passes. No docker probe runs.

    ``appliance_profile``: off a WIFI_AP host ``cmd_net_precondition`` short-
    circuits to EXIT_SKIP (the daemon owns no radio there), so the run-the-checks
    contract only exists on the appliance.
    """
    if any(shutil.which(b) is None for b in ("nmcli", "iw", "ip", "sudo", "systemctl")):
        pytest.skip("net binaries not all present in this environment")
    monkeypatch.setattr(pf, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(pf, "boot_blocked_path", lambda: tmp_path / "BOOT_BLOCKED")
    monkeypatch.setattr(pf, "_default_repo_root", lambda: tmp_path)
    rc = pf.cmd_net_precondition()
    assert rc == pf.EXIT_OK


def test_cmd_net_precondition_skips_when_splatfarm_owns_radio(monkeypatch) -> None:
    """Radio mutual-exclusivity: when splatfarm has claimed the shared MT7925
    radio, the net daemon STANDS DOWN cleanly (EXIT_SKIP -> systemd condition-
    skip, NOT a crash-loop to 'failed' fighting for :80). Checked before any
    FS/binary probe, so it fires regardless of the box's toolchain or state dir."""
    from meeting_scribe import radio_claim

    monkeypatch.setattr(radio_claim, "splat_owns_radio", lambda: True)
    assert pf.cmd_net_precondition() == pf.EXIT_SKIP


def test_cmd_precondition_skips_when_splatfarm_owns_radio(monkeypatch) -> None:
    """The MAIN service guard mirrors the net daemon: in splat mode :443 belongs
    to the splat viewer, so meeting-scribe.service must also condition-skip
    rather than crash-loop on :443."""
    from meeting_scribe import radio_claim

    monkeypatch.setattr(radio_claim, "splat_owns_radio", lambda: True)
    assert pf.cmd_precondition() == pf.EXIT_SKIP


def test_exit_skip_is_a_clean_condition_code() -> None:
    """EXIT_SKIP must be a non-zero ExecCondition 'condition-not-met' code in
    1..254, distinct from the failure codes, so the unit shows skipped (clean),
    never confused with a hard/blocked failure."""
    assert pf.EXIT_SKIP not in (pf.EXIT_OK, pf.EXIT_HARD_FAIL, pf.EXIT_BLOCKED)
    assert 1 <= pf.EXIT_SKIP <= 254


def test_cmd_net_precondition_blocks_on_boot_blocker(
    tmp_path, monkeypatch, appliance_profile
) -> None:
    """If a BOOT_BLOCKED marker exists, the daemon must NOT start.
    Mirrors the contract for the main service's cmd_precondition.

    ``appliance_profile``: the boot-blocker check only runs once the WIFI_AP
    gate is passed; off-appliance ``cmd_net_precondition`` returns EXIT_SKIP
    before it ever looks at the marker.
    """
    monkeypatch.setattr(pf, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(pf, "boot_blocked_path", lambda: tmp_path / "BOOT_BLOCKED")
    monkeypatch.setattr(pf, "_default_repo_root", lambda: tmp_path)
    (tmp_path / "BOOT_BLOCKED").write_text("manual marker\n")
    rc = pf.cmd_net_precondition()
    assert rc == pf.EXIT_BLOCKED


def test_cmd_net_precondition_no_compose_probe(tmp_path, monkeypatch, appliance_profile) -> None:
    """Belt-and-braces: even if the compose file is broken (or
    missing), the net-precondition gate stays green. This is the
    architectural guarantee that the daemon survives an unrelated
    breakage in the meeting-scribe app config.

    ``appliance_profile``: as above, the gate must run its checks (not
    EXIT_SKIP) for "stays green" to mean anything, which needs a WIFI_AP host.
    """
    if any(shutil.which(b) is None for b in ("nmcli", "iw", "ip", "sudo", "systemctl")):
        pytest.skip("net binaries not all present in this environment")
    monkeypatch.setattr(pf, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(pf, "boot_blocked_path", lambda: tmp_path / "BOOT_BLOCKED")
    # Repo root has no docker-compose.gb10.yml at all.
    monkeypatch.setattr(pf, "_default_repo_root", lambda: tmp_path)
    rc = pf.cmd_net_precondition()
    assert rc == pf.EXIT_OK
