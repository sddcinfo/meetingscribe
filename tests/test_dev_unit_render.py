"""A1: the dev sidecar systemd unit renders with the right isolation.

The critical assertion (A1a) is that the dev ExecStart does NOT go through the
``@operator_command`` ``start`` path, which would re-exec into the prod operator
checkout and discard the dev clone. It runs ``-m meeting_scribe.server`` in
place instead.
"""

from __future__ import annotations

from meeting_scribe.cli._common import _DEV_SYSTEMD_UNIT
from meeting_scribe.cli.install_service import _render_unit


def test_dev_execstart_is_non_reexecing() -> None:
    body = _render_unit("dev")
    # Runs the server module directly (server.main via __main__).
    assert "-m meeting_scribe.server" in body
    # Must NOT invoke the operator-command `start` path.
    assert "meeting_scribe start" not in body
    assert " start --foreground" not in body


def test_dev_unit_has_a3_env_block() -> None:
    body = _render_unit("dev")
    for line in (
        "Environment=SCRIBE_INSTANCE=dev",
        "Environment=SCRIBE_PORT=8080",
        "Environment=SCRIBE_DEV_NO_DEVICE_TOUCH=1",
        "Environment=SCRIBE_DEV_NO_BACKEND_RECOVERY=1",
        "Environment=SCRIBE_DISABLE_CAPTIVE_HTTP=1",
        "Environment=SCRIBE_DISABLE_MDNS=1",
        "Environment=SCRIBE_DISABLE_KIOSK_LISTENER=1",
        "Environment=MEETING_SCRIBE_DISABLE_SPEAKERPHONE_UDS=1",
        "Environment=SCRIBE_COOKIE_SUFFIX=_dev",
        "Environment=SCRIBE_DATA_ROOT=/data/meeting-scribe-dev",
        "Environment=HF_HOME=/data/huggingface",
    ):
        assert line in body, f"missing dev env line: {line}"
    # Isolated XDG + auth paths carry the -dev suffix.
    assert ".config-meeting-scribe-dev" in body
    assert ".local/state-meeting-scribe-dev" in body
    assert "admin-secret" in body
    assert "session-salt" in body


def test_dev_unit_no_ap_teardown_and_no_sync() -> None:
    body = _render_unit("dev")
    # No ExecStopPost AP teardown directive on the dev sidecar.
    assert "ExecStopPost=" not in body
    # The sync-backends .env mirroring is gone: endpoints are chart-pinned
    # constants, so the unit must not carry any ExecStartPre sync.
    assert "sync-backends" not in body
    assert "ExecStartPre=" not in body
    assert "[Install]" in body
    assert "WantedBy=default.target" in body


def test_dev_unit_sources_dotenv_before_env_block() -> None:
    """The dev ExecStart bypasses the CLI (so load_deployment_env never runs);
    the unit itself sources .env for ad-hoc operator overrides, and BEFORE the
    Environment= block so dev listener keys (SCRIBE_PORT etc.) always win."""
    body = _render_unit("dev")
    env_file_lines = [line for line in body.splitlines() if line.startswith("EnvironmentFile=")]
    assert len(env_file_lines) == 1
    assert env_file_lines[0].startswith("EnvironmentFile=-")
    assert env_file_lines[0].endswith("/.env")
    assert body.index("EnvironmentFile=") < body.index("Environment=SCRIBE_INSTANCE=dev")


def test_dev_unit_name() -> None:
    assert _DEV_SYSTEMD_UNIT == "meeting-scribe-dev.service"
