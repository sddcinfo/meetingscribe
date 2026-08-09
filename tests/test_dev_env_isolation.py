"""A3: every var in the dev unit's env block routes state into the dev tree.

Sets the A3 isolation env block and asserts each resolver lands under the dev
config/state/data/auth trees, never prod's. This is the unit-level half of the
plan's "dev writes land only under the dev trees" isolation check; it also
documents that all these vars were already honored by the codebase (the dev
sidecar seams predate this work).
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture
def dev_env(monkeypatch, tmp_path: Path) -> dict[str, Path]:
    """Apply the A3 env block rooted at a tmp home."""
    cfg = tmp_path / ".config-meeting-scribe-dev"
    state_home = tmp_path / ".local" / "state-meeting-scribe-dev"
    data_home = tmp_path / ".local" / "share-meeting-scribe-dev"
    data_root = tmp_path / "data" / "meeting-scribe-dev"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    monkeypatch.setenv("SCRIBE_STATE_DIR", str(state_home / "var-lib"))
    monkeypatch.setenv("SCRIBE_DATA_ROOT", str(data_root))
    monkeypatch.setenv("SCRIBE_ADMIN_SECRET_FILE", str(cfg / "meeting-scribe" / "admin-secret"))
    monkeypatch.setenv(
        "MEETING_SCRIBE_SESSION_SALT_PATH", str(cfg / "meeting-scribe" / "session-salt")
    )
    return {
        "cfg": cfg,
        "state_home": state_home,
        "data_home": data_home,
        "data_root": data_root,
    }


def test_config_dir_isolated(dev_env) -> None:
    from meeting_scribe import paths

    assert paths._config_dir() == dev_env["cfg"] / "meeting-scribe"
    assert paths.enrollments_dir() == dev_env["cfg"] / "meeting-scribe" / "enrollments"


def test_data_root_isolated(dev_env) -> None:
    from meeting_scribe import paths

    assert paths.resolve_data_root() == dev_env["data_root"]


def test_state_dir_isolated(dev_env) -> None:
    from meeting_scribe import setup_state

    assert setup_state._state_dir() == dev_env["state_home"] / "var-lib"
    # The canonical /var/lib/meeting-scribe is NOT used under the override.
    assert "/var/lib/meeting-scribe" not in str(setup_state._state_dir())


def test_admin_secret_path_isolated(dev_env) -> None:
    from meeting_scribe.terminal import auth

    assert auth._env_path() == dev_env["cfg"] / "meeting-scribe" / "admin-secret"


def test_session_salt_path_isolated(dev_env) -> None:
    from meeting_scribe.server_support import admin_auth_init

    assert (
        admin_auth_init._session_salt_path() == dev_env["cfg"] / "meeting-scribe" / "session-salt"
    )


def test_runtime_config_path_isolated(dev_env) -> None:
    from meeting_scribe import runtime_config

    assert runtime_config._default_path() == (
        dev_env["data_home"] / "meeting-scribe" / "runtime-config.json"
    )
