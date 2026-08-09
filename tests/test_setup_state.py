"""Tests for the deterministic, headless appliance-claim state.

The first-touch wizard (claim_setup / read_credentials / ack /
cancel / setup-pending) was removed. Claiming the box is now a pure
``ensure_claimed`` call that persists the deterministic credential
HMACs + the ``setup-complete`` marker. The AP stays OWE forever; auth
happens at the application layer via the guest PIN or admin password.
"""

from __future__ import annotations

import hmac as _hmac
import os
from pathlib import Path

import pytest

from meeting_scribe import setup_state


@pytest.fixture(autouse=True)
def _state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("SCRIBE_STATE_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def admin_secret() -> bytes:
    return b"x" * 64


# ── Predicates ───────────────────────────────────────────────────


def test_predicates_clean_state(_state_dir: Path) -> None:
    assert setup_state.is_setup_complete() is False
    assert setup_state.auth_version() == 1


def test_bump_auth_version_persists(_state_dir: Path) -> None:
    assert setup_state.bump_auth_version() == 2
    assert setup_state.bump_auth_version() == 3
    assert setup_state.auth_version() == 3


def test_bump_and_rotate_invalidates_admin_cookie(
    _state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``bump_auth_version_and_rotate`` rotates the live admin signer
    so a cookie minted before the bump fails verify after the bump.
    This is the in-process invalidation guarantee factory_reset
    relies on (vs. waiting for the next restart)."""
    from meeting_scribe.runtime import state
    from meeting_scribe.terminal.auth import (
        AdminSecretStore,
        CookieSigner,
        derive_cookie_subkey,
    )

    secret_path = _state_dir / "admin-secret"
    admin_secret = AdminSecretStore.load_or_create(secret_path)
    boot_id = b"\x07" * 32
    monkeypatch.setattr(state, "_terminal_admin_secret", admin_secret)
    monkeypatch.setattr(state, "boot_session_id", boot_id)
    initial_subkey = derive_cookie_subkey(admin_secret.secret, boot_id, setup_state.auth_version())
    signer = CookieSigner(secret=initial_subkey, max_age_seconds=60)
    monkeypatch.setattr(state, "_terminal_cookie_signer", signer)

    # Mint a cookie under the current version.
    cookie = signer.issue()
    assert signer.verify(cookie) is True

    # Bump + rotate. The same cookie no longer verifies.
    setup_state.bump_auth_version_and_rotate()
    assert signer.verify(cookie) is False, (
        "rotate_secret must replace the signer's HMAC key in-place so "
        "pre-bump cookies stop verifying immediately"
    )


def test_mark_setup_complete(_state_dir: Path) -> None:
    assert setup_state.is_setup_complete() is False
    setup_state.mark_setup_complete()
    assert setup_state.is_setup_complete() is True


# ── ensure_claimed (headless claim) ──────────────────────────────


def test_ensure_claimed_fresh_writes_all_artifacts(_state_dir: Path, admin_secret: bytes) -> None:
    """A fresh box → all three auth artifacts written + matching HMACs."""
    written = setup_state.ensure_claimed(admin_secret=admin_secret)
    assert written == {"admin_hmac": True, "guest_pin_hmac": True, "marker": True}

    assert setup_state.is_setup_complete() is True
    expected_admin = _hmac.new(
        admin_secret, setup_state._effective_admin_password().encode(), "sha256"
    ).hexdigest()
    expected_pin = _hmac.new(
        admin_secret, setup_state._mint_guest_pin().encode(), "sha256"
    ).hexdigest()
    assert (_state_dir / "admin-password-hmac").read_text().strip() == expected_admin
    assert (_state_dir / "guest-pin-hmac").read_text().strip() == expected_pin
    # The minted credentials round-trip through the verifiers.
    assert setup_state.verify_admin_password(
        setup_state._effective_admin_password(), admin_secret=admin_secret
    )
    assert setup_state.verify_guest_pin(setup_state._mint_guest_pin(), admin_secret=admin_secret)


def test_ensure_claimed_idempotent(_state_dir: Path, admin_secret: bytes) -> None:
    """Second call writes nothing - all artifacts already present."""
    setup_state.ensure_claimed(admin_secret=admin_secret)
    again = setup_state.ensure_claimed(admin_secret=admin_secret)
    assert again == {"admin_hmac": False, "guest_pin_hmac": False, "marker": False}


def test_ensure_claimed_repairs_missing_hmac_with_marker_present(
    _state_dir: Path, admin_secret: bytes
) -> None:
    """Marker-complete but a lost HMAC → repaired even though the marker
    already exists (the verifier would otherwise stay broken forever)."""
    setup_state.mark_setup_complete()
    (_state_dir / "admin-password-hmac").write_text("deadbeef")  # pretend a custom cred exists
    # guest-pin-hmac is missing entirely.
    written = setup_state.ensure_claimed(admin_secret=admin_secret)
    assert written == {"admin_hmac": False, "guest_pin_hmac": True, "marker": False}
    # The pre-existing admin HMAC is preserved (not clobbered).
    assert (_state_dir / "admin-password-hmac").read_text().strip() == "deadbeef"
    assert (_state_dir / "guest-pin-hmac").exists()


def test_ensure_claimed_honours_custom_admin_password(
    _state_dir: Path, admin_secret: bytes
) -> None:
    """A custom ``admin-login-password`` is honoured: ensure_claimed
    writes the HMAC for the *effective* (custom) password, not the
    deterministic default. (Write the file directly to avoid the OS
    ``chpasswd`` rotation in ``set_admin_login_password``.)"""
    custom = "operator-set-credential-123"
    (_state_dir / "admin-login-password").write_text(custom)

    written = setup_state.ensure_claimed(admin_secret=admin_secret)
    assert written["admin_hmac"] is True
    assert setup_state.verify_admin_password(custom, admin_secret=admin_secret)
    assert not setup_state.verify_admin_password(
        setup_state._mint_admin_password(), admin_secret=admin_secret
    )


# ── Admin password / guest PIN verification ─────────────────────


def test_verify_admin_password_pre_claim_returns_false(
    _state_dir: Path, admin_secret: bytes
) -> None:
    """Pre-claim, no ``admin-password-hmac`` file exists. The verifier
    returns False so an unclaimed box can't mint cookies."""
    assert setup_state.verify_admin_password("anything", admin_secret=admin_secret) is False


def test_verify_admin_password_post_claim_round_trip(_state_dir: Path, admin_secret: bytes) -> None:
    """Direct HMAC write → ``verify_admin_password`` round trip. The
    HMAC stored on disk under ``admin-password-hmac`` accepts the
    same password and rejects others."""
    import hmac

    # Don't use the production-shaped ``DellMeetingAdmin<NNNN>`` form
    # in test fixtures - secret scanners (GitGuardian) flag any
    # commit that looks like a deployed appliance's password.
    candidate = "test-fixture-credential-XYZ"
    expected = hmac.new(admin_secret, candidate.encode("utf-8"), "sha256").hexdigest()
    (_state_dir / "admin-password-hmac").write_text(expected)
    assert setup_state.verify_admin_password(candidate, admin_secret=admin_secret) is True


def test_verify_admin_password_wrong_secret(_state_dir: Path, admin_secret: bytes) -> None:
    """Stored HMAC is for one password; verifying any other returns
    False (constant-time mismatch)."""
    import hmac

    expected = hmac.new(admin_secret, b"the-real-one", "sha256").hexdigest()
    (_state_dir / "admin-password-hmac").write_text(expected)
    assert setup_state.verify_admin_password("not-it", admin_secret=admin_secret) is False
    assert setup_state.verify_admin_password("", admin_secret=admin_secret) is False


def test_verify_guest_pin_match(_state_dir: Path, admin_secret: bytes) -> None:
    setup_state.ensure_claimed(admin_secret=admin_secret)
    assert setup_state.verify_guest_pin(setup_state._mint_guest_pin(), admin_secret=admin_secret)


def test_verify_guest_pin_mismatch(_state_dir: Path, admin_secret: bytes) -> None:
    setup_state.ensure_claimed(admin_secret=admin_secret)
    assert not setup_state.verify_guest_pin("0000", admin_secret=admin_secret)


def test_verify_guest_pin_no_hmac_file(_state_dir: Path, admin_secret: bytes) -> None:
    """Pre-claim → constant-time false (no info leak)."""
    assert not setup_state.verify_guest_pin("1234", admin_secret=admin_secret)


def test_verify_guest_pin_rejects_non_4digit(_state_dir: Path, admin_secret: bytes) -> None:
    setup_state.ensure_claimed(admin_secret=admin_secret)
    for bad in ("", "abc", "12345", "abcd", "12 34"):
        assert not setup_state.verify_guest_pin(bad, admin_secret=admin_secret)


# ── factory_reset ────────────────────────────────────────────────


def test_factory_reset_clears_state_and_bumps_auth_version(
    _state_dir: Path, admin_secret: bytes
) -> None:
    setup_state.ensure_claimed(admin_secret=admin_secret)
    starting_version = setup_state.auth_version()

    setup_state.factory_reset()

    assert setup_state.auth_version() == starting_version + 1
    assert not setup_state.is_setup_complete()
    assert not (_state_dir / "admin-password-hmac").exists()
    assert not (_state_dir / "recovery-code-hmac").exists()
    assert not (_state_dir / "guest-pin-hmac").exists()


def test_factory_reset_then_ensure_claimed_recovers(_state_dir: Path, admin_secret: bytes) -> None:
    """Reset wipes the artifacts; the next ensure_claimed (run at boot)
    re-mints them - the zero-touch recovery contract."""
    setup_state.ensure_claimed(admin_secret=admin_secret)
    setup_state.factory_reset()
    assert not setup_state.is_setup_complete()
    written = setup_state.ensure_claimed(admin_secret=admin_secret)
    assert written == {"admin_hmac": True, "guest_pin_hmac": True, "marker": True}
    assert setup_state.is_setup_complete()


def test_factory_reset_calls_optional_regen(_state_dir: Path) -> None:
    fired: list[bool] = []

    def regen() -> None:
        fired.append(True)

    setup_state.factory_reset(regenerate_secrets=regen)
    assert fired == [True]


# ── Wizard removal ──────────────────────────────────────────────


def test_wizard_machinery_removed() -> None:
    """The first-touch wizard is gone - no claim/read/ack/cancel API and
    no ``routes.setup`` module remain."""
    import importlib

    for gone in (
        "claim_setup",
        "read_credentials",
        "ack_credentials_saved",
        "cancel_setup",
        "SetupCredentials",
        "ClaimResult",
    ):
        assert not hasattr(setup_state, gone), f"{gone} should have been removed"

    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("meeting_scribe.routes.setup")


# ── Concurrency lock ────────────────────────────────────────────


def test_lock_excludes_concurrent_writers(_state_dir: Path, admin_secret: bytes) -> None:
    import errno
    import fcntl

    setup_state.ensure_claimed(admin_secret=admin_secret)
    lock_path = _state_dir / "setup.lock"
    fd_a = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd_a, fcntl.LOCK_EX | fcntl.LOCK_NB)
    fd_b = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        with pytest.raises(OSError) as exc_info:
            fcntl.flock(fd_b, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert exc_info.value.errno in (errno.EAGAIN, errno.EACCES)
    finally:
        fcntl.flock(fd_a, fcntl.LOCK_UN)
        os.close(fd_a)
        os.close(fd_b)
