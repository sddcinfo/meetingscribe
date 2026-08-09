"""``meeting-scribe install-service-net`` - net-daemon systemd unit.

Tests the rendered unit body's contract. The actual systemd
``daemon-reload`` + ``enable`` calls aren't exercised here (they
need a live user manager); those are smoke-tested at install time
in bootstrap.sh.
"""

from __future__ import annotations

import pytest

from meeting_scribe.cli.install_service import _render_unit


def test_render_unit_net_has_correct_exec_start() -> None:
    """The net unit's ExecStart must invoke ``meeting_scribe.net_daemon``
    (the package), NOT the main service entry point."""
    body = _render_unit(kind="net")
    assert "ExecStart=" in body
    assert "meeting_scribe.net_daemon serve" in body
    # Belt-and-braces: must NOT accidentally invoke the main service.
    assert "meeting_scribe start --foreground" not in body


def test_render_unit_net_uses_narrow_preflight() -> None:
    """``ExecCondition=`` must use ``--mode=net-precondition`` - the
    whole point of splitting the daemon out is to skip docker/k3s
    probes at boot."""
    body = _render_unit(kind="net")
    assert "preflight --mode=net-precondition" in body
    # The main service's wide preflight modes MUST NOT appear in this
    # unit body.
    assert "preflight --mode=boot" not in body
    assert "preflight --mode=precondition" not in body or (
        body.count("preflight --mode=") == 1  # only the net-precondition line
    )


def test_render_unit_net_has_no_exec_start_pre() -> None:
    """No 720s wait window - the daemon's own boot sequence brings
    the AP up synchronously before listener startup, so the systemd
    pre-start gate stays empty."""
    body = _render_unit(kind="net")
    assert "ExecStartPre=" not in body


def test_render_unit_net_kill_mode_process() -> None:
    """``KillMode=process`` so SIGTERM hits ONLY the daemon process -
    the AP stays up across daemon restart (NM persists profile)."""
    body = _render_unit(kind="net")
    assert "KillMode=process" in body
    # The main service uses ``KillMode=control-group`` - would kill
    # children including any spawned helpers. Daemon must NOT.
    assert "KillMode=control-group" not in body


def test_render_unit_net_no_stop_post() -> None:
    """No ExecStopPost - the daemon must NEVER tear down nmcli state
    on stop. AP / STA / WGCF profiles persist across restarts."""
    body = _render_unit(kind="net")
    assert "ExecStopPost=" not in body


def test_render_unit_net_restart_settings() -> None:
    """systemd Restart=on-failure with a 5s back-off + the reserved
    exit codes 64/65 (hard non-retriable preflight failures)."""
    body = _render_unit(kind="net")
    assert "Restart=on-failure" in body
    assert "RestartSec=5" in body
    assert "RestartPreventExitStatus=64 65" in body


def test_render_unit_net_install_target() -> None:
    """``WantedBy=default.target`` so the unit autostarts at boot once
    linger is enabled - mirrors the main service's pattern."""
    body = _render_unit(kind="net")
    assert "[Install]" in body
    assert "WantedBy=default.target" in body


def test_render_unit_main_unchanged() -> None:
    """Regression guard: the main service's unit body still carries the
    ExecStopPost shutdown audit + control-group kill mode, and the ``kind="net"``
    refactor did not alter the ``kind="main"`` output.

    Auth-first (snowflake): the main unit no longer has the blocking
    ``preflight --mode=boot --wait 720`` ExecStartPre - the auth plane binds in
    seconds and backends warm in the background, so the boot path carries no
    model-readiness wait.
    """
    body = _render_unit(kind="main")
    assert "preflight --mode=boot" not in body
    assert "ExecStartPre=" not in body
    assert "ExecStopPost=" in body
    assert "KillMode=control-group" in body


def test_render_unit_rejects_unknown_kind() -> None:
    """Defensive: bad kind raises immediately rather than silently
    producing a wrong unit body."""
    with pytest.raises(ValueError, match="unknown kind"):
        _render_unit(kind="kiosk")
