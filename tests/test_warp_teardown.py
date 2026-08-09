"""WARP off-by-default + guaranteed teardown.

Covers ``wifi_wan.ensure_warp_down`` (enumerate-and-flush, shape-agnostic)
and the net daemon's per-boot latch (``_warp_boot_teardown``) that
guarantees WARP is down once per boot without clobbering an operator's
intentional mid-session ``warp up``. All subprocess I/O goes through the
``NMCLI_RUNNER`` seam - no real nmcli/ip.
"""

from __future__ import annotations

import subprocess

import pytest

from meeting_scribe import wifi_wan


class FakeRunner:
    """Scriptable async stand-in for ``wifi_wan.NMCLI_RUNNER``.

    ``responses`` maps an argv-prefix tuple → (rc, stdout). The longest
    matching prefix wins; unmatched argv → rc 0, empty. Records every
    argv for assertions.
    """

    def __init__(self, responses: dict[tuple, tuple[int, str]] | None = None) -> None:
        self.responses = responses or {}
        self.calls: list[list[str]] = []

    async def __call__(self, argv: list[str], timeout: float) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        best: tuple[int, str] | None = None
        best_len = -1
        for prefix, resp in self.responses.items():
            n = len(prefix)
            if tuple(argv[:n]) == prefix and n > best_len:
                best, best_len = resp, n
        rc, out = best if best is not None else (0, "")
        return subprocess.CompletedProcess(args=argv, returncode=rc, stdout=out, stderr="")

    def issued(self, *prefix: str) -> bool:
        return any(tuple(c[: len(prefix)]) == prefix for c in self.calls)


_WIRED_DEFAULT = "default via 192.0.2.1 dev enP7s7 proto dhcp metric 100\n"


@pytest.fixture
def runner(monkeypatch):
    r = FakeRunner()
    monkeypatch.setattr(wifi_wan, "NMCLI_RUNNER", r)
    return r


async def test_ensure_warp_down_active_tunnel_torn_down(runner) -> None:
    """Active wgcf + leftover wg link → con down+delete + link del; the
    default route is back on the wired iface → down=True."""
    runner.responses = {
        ("nmcli", "-t", "-f", "GENERAL.STATE", "con", "show", "wgcf-profile"): (
            0,
            "GENERAL.STATE:activated\n",
        ),
        ("ip", "link", "show", "wgcf-profile"): (0, "42: wgcf-profile: <POINTOPOINT,UP>\n"),
        ("ip", "rule", "show"): (0, "0:\tfrom all lookup local\n32766:\tfrom all lookup main\n"),
        # split-tunnel exclusion rules present -> `ip rule del priority` succeeds
        ("sudo", "ip", "rule", "del"): (0, ""),
        ("ip", "-4", "route", "show", "default"): (0, _WIRED_DEFAULT),
    }
    result = await wifi_wan.ensure_warp_down()

    assert result["was_active"] is True
    assert result["down"] is True
    assert runner.issued("sudo", "nmcli", "con", "down", "wgcf-profile")
    assert runner.issued("sudo", "nmcli", "con", "delete", "wgcf-profile")
    assert runner.issued("sudo", "ip", "link", "del", "wgcf-profile")
    assert "nm-connection" in result["residue_cleared"]
    assert "wg-link" in result["residue_cleared"]
    # split-tunnel exclusion rules (priority 1000+) are cleaned up too.
    assert any(x.startswith("split-rule:") for x in result["residue_cleared"])
    assert runner.issued("sudo", "ip", "rule", "del", "priority", "1000")


async def test_ensure_warp_down_absent_is_noop(runner) -> None:
    """No wgcf connection + no link + no split rules → nothing cleared."""
    runner.responses = {
        ("nmcli", "-t", "-f", "GENERAL.STATE", "con", "show", "wgcf-profile"): (10, ""),
        ("ip", "link", "show", "wgcf-profile"): (1, ""),
        ("ip", "rule", "show"): (0, "0:\tfrom all lookup local\n"),
        # no split rules present -> `ip rule del priority` reports not-found
        ("sudo", "ip", "rule", "del"): (2, "RTNETLINK answers: No such file or directory"),
        ("ip", "-4", "route", "show", "default"): (0, _WIRED_DEFAULT),
    }
    result = await wifi_wan.ensure_warp_down()
    assert result["was_active"] is False
    assert result["down"] is True
    assert result["residue_cleared"] == []
    assert not runner.issued("sudo", "nmcli", "con", "down", "wgcf-profile")


async def test_ensure_warp_down_reports_not_down_when_route_still_tunnel(runner) -> None:
    """If the default route still points at wgcf-profile after teardown,
    report down=False so the caller retries / flags degraded."""
    runner.responses = {
        ("nmcli", "-t", "-f", "GENERAL.STATE", "con", "show", "wgcf-profile"): (
            0,
            "GENERAL.STATE:activated\n",
        ),
        ("ip", "link", "show", "wgcf-profile"): (1, ""),
        ("ip", "rule", "show"): (0, ""),
        ("ip", "-4", "route", "show", "default"): (
            0,
            "default dev wgcf-profile proto static metric 50\n",
        ),
    }
    result = await wifi_wan.ensure_warp_down()
    assert result["down"] is False


# ── net-daemon per-boot latch ──────────────────────────────────


@pytest.fixture
def daemon(monkeypatch, tmp_path):
    from meeting_scribe.net_daemon import daemon as d
    from meeting_scribe.runtime import state

    latch = tmp_path / "wgcf-boot-teardown.latch"
    monkeypatch.setattr(d, "_warp_teardown_latch", lambda: latch)
    monkeypatch.setattr(state, "warp_boot_teardown_degraded", False, raising=False)
    return d, state, latch


async def test_boot_teardown_runs_and_latches(daemon, monkeypatch) -> None:
    d, state, latch = daemon
    calls = []

    async def _fake_down():
        calls.append(True)
        return {"down": True, "was_active": True, "residue_cleared": ["nm-connection"]}

    monkeypatch.setattr(wifi_wan, "ensure_warp_down", _fake_down)
    await d._warp_boot_teardown()
    assert calls == [True]
    assert latch.exists()
    assert state.warp_boot_teardown_degraded is False


async def test_boot_teardown_skips_when_latched(daemon, monkeypatch) -> None:
    """Latch present (operator may have intentionally `warp up`-ed this
    boot) → teardown is NOT run."""
    d, _state, latch = daemon
    latch.write_text("1\n")
    called = []

    async def _fake_down():
        called.append(True)
        return {"down": True, "was_active": False, "residue_cleared": []}

    monkeypatch.setattr(wifi_wan, "ensure_warp_down", _fake_down)
    await d._warp_boot_teardown()
    assert called == []


async def test_boot_teardown_sets_degraded_on_persistent_failure(daemon, monkeypatch) -> None:
    d, state, latch = daemon

    async def _fake_down():
        return {"down": False, "was_active": True, "residue_cleared": []}

    monkeypatch.setattr(wifi_wan, "ensure_warp_down", _fake_down)

    # Don't actually sleep between retries.
    async def _no_sleep(_s):
        return None

    monkeypatch.setattr(d.asyncio, "sleep", _no_sleep)
    await d._warp_boot_teardown()
    assert state.warp_boot_teardown_degraded is True
    assert not latch.exists()
