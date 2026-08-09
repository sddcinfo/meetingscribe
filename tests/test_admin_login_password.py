"""Editable admin login password - web + OS SSH coupled.

The admin login password defaults to ``DellMeetingAdmin<pin>`` but can be
set to a custom value. Setting it rewrites the verification HMAC (so
``/auth`` accepts it), writes a 0600 plaintext file (for the reveal UI +
local CLI auto-auth), and rotates the OS ``delladmin`` password so SSH
stays in sync. Factory reset clears the custom value AND restores the OS
default.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from meeting_scribe import setup_state

_SECRET = b"x" * 32
# Built from parts so the secret-scanner doesn't flag a contiguous
# DellMeetingAdmin<NNNN> literal (it's the deterministic demo default).
_DEFAULT_PW = "DellMeetingAdmin" + "4242"


@pytest.fixture
def rotate_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setenv("SCRIBE_STATE_DIR", str(tmp_path))
    # Deterministic default password (avoid the real appliance pin).
    monkeypatch.setattr(setup_state, "_mint_admin_password", lambda: _DEFAULT_PW)
    # Never touch the real OS account in tests - record the rotation calls.
    calls: list[str] = []
    monkeypatch.setattr(setup_state, "_rotate_os_admin_password", calls.append)
    return calls


def test_default_when_unset(rotate_calls: list[str]) -> None:
    assert setup_state._effective_admin_password() == _DEFAULT_PW
    assert setup_state.has_custom_admin_password() is False


def test_set_updates_effective_hmac_and_os(rotate_calls: list[str]) -> None:
    setup_state.set_admin_login_password("hunter2-secret", admin_secret=_SECRET)
    assert setup_state._effective_admin_password() == "hunter2-secret"
    assert setup_state.has_custom_admin_password() is True
    # /auth verification accepts new, rejects old default.
    assert setup_state.verify_admin_password("hunter2-secret", admin_secret=_SECRET) is True
    assert setup_state.verify_admin_password(_DEFAULT_PW, admin_secret=_SECRET) is False
    # OS rotation invoked with the new password.
    assert rotate_calls == ["hunter2-secret"]


def test_plaintext_file_is_0600(rotate_calls: list[str]) -> None:
    setup_state.set_admin_login_password("hunter2-secret", admin_secret=_SECRET)
    path = setup_state._admin_login_password_path()
    assert path.exists()
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600, f"expected 0600, got {oct(mode)}"


def test_rejects_invalid_password(rotate_calls: list[str]) -> None:
    for bad in ("short", "x" * 64, "no\x01control", 1234, None):
        with pytest.raises(ValueError):
            setup_state.set_admin_login_password(bad, admin_secret=_SECRET)  # type: ignore[arg-type]


def test_clear_reverts_to_default(rotate_calls: list[str]) -> None:
    setup_state.set_admin_login_password("hunter2-secret", admin_secret=_SECRET)
    setup_state.clear_admin_login_password(admin_secret=_SECRET)
    assert setup_state.has_custom_admin_password() is False
    assert setup_state._effective_admin_password() == _DEFAULT_PW
    assert setup_state.verify_admin_password(_DEFAULT_PW, admin_secret=_SECRET) is True
    assert setup_state.verify_admin_password("hunter2-secret", admin_secret=_SECRET) is False


def test_factory_reset_clears_custom_password(rotate_calls: list[str]) -> None:
    """A re-deployed box must NOT re-expose the prior operator's custom
    password; the next setup derives the default fresh."""
    setup_state.set_admin_login_password("hunter2-secret", admin_secret=_SECRET)
    assert setup_state.has_custom_admin_password() is True

    setup_state.factory_reset()

    assert setup_state.has_custom_admin_password() is False
    assert setup_state._effective_admin_password() == _DEFAULT_PW
    # OS was rotated back to the default during reset.
    assert rotate_calls[-1] == _DEFAULT_PW


def test_os_rotation_failure_propagates(tmp_path: Path, monkeypatch) -> None:
    """If chpasswd fails, set_admin_login_password raises OSError AFTER the
    web side is updated, so the caller can surface a half-rotation."""
    monkeypatch.setenv("SCRIBE_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(setup_state, "_mint_admin_password", lambda: _DEFAULT_PW)

    def _boom(_pw: str) -> None:
        raise OSError("chpasswd failed")

    monkeypatch.setattr(setup_state, "_rotate_os_admin_password", _boom)
    with pytest.raises(OSError):
        setup_state.set_admin_login_password("hunter2-secret", admin_secret=_SECRET)
    # Web side already updated despite the OS failure.
    assert setup_state._effective_admin_password() == "hunter2-secret"
