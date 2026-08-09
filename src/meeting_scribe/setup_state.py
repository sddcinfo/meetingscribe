"""Appliance claim state - deterministic, headless, no first-touch wizard.

Persistent layout under ``/var/lib/meeting-scribe/`` (env override
``SCRIBE_STATE_DIR`` for tests). The credentials are deterministic
(``DellMeetingAdmin<pin>`` admin password + the 4-digit guest PIN, both
derived from the appliance identity), so claiming the box is purely a
matter of persisting their verification HMACs - there is no interactive
wizard and nothing irreplaceable is generated.

Live files:
  * ``admin-password-hmac`` - admin sign-in HMAC
  * ``guest-pin-hmac`` - 4-digit guest PIN HMAC
  * ``setup-complete`` - "this box has been claimed" marker
  * ``auth-version`` - int that participates in
    ``CookieSigner`` HKDF info; bumping invalidates every cookie

``ensure_claimed()`` writes any missing artifact and is called at
daemon/server startup (and via ``meeting-scribe claim``), so a fresh or
reimaged box is sign-in-ready the moment the admin listener binds - no
browser, no dependency on the slow main service. It is idempotent and
repair-oriented: a box that lost an HMAC to manual cleanup is healed on
the next boot even when the ``setup-complete`` marker already exists.

Every mutation acquires ``setup.lock`` via ``fcntl.LOCK_EX``; reads
acquire ``LOCK_SH``.

The AP stays OWE forever; auth happens at the application layer via the
guest PIN or admin password (see ``routes/guest_auth.py``).
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hmac as _hmac
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)


# ── Constants ────────────────────────────────────────────────────


LOCK_TIMEOUT_S: float = 30.0


def _state_dir() -> Path:
    override = os.environ.get("SCRIBE_STATE_DIR", "").strip()
    return Path(override) if override else Path("/var/lib/meeting-scribe")


def _setup_complete_marker() -> Path:
    return _state_dir() / "setup-complete"


def _setup_lock_path() -> Path:
    return _state_dir() / "setup.lock"


def _auth_version_path() -> Path:
    return _state_dir() / "auth-version"


def _admin_password_hmac_path() -> Path:
    return _state_dir() / "admin-password-hmac"


def _admin_login_password_path() -> Path:
    """0600 file holding the operator's CUSTOM admin login password
    (plaintext) when set. Absent ⇒ the deterministic default is in force.

    Plaintext (not just the HMAC) because the value must be displayable
    in the admin UI and usable by the local CLI auto-auth. It lives in a
    dedicated 0600 file - NOT settings.json - so it stays out of the
    broadly-readable settings blob / support bundles."""
    return _state_dir() / "admin-login-password"


def _guest_pin_hmac_path() -> Path:
    return _state_dir() / "guest-pin-hmac"


# ── Locking ──────────────────────────────────────────────────────


@contextlib.contextmanager
def _ex_lock(timeout: float = LOCK_TIMEOUT_S):
    """``LOCK_EX`` on ``setup.lock``; mutations wrap in this. Lock
    file is kernel-cleaned on crash so a stale wizard server can
    never strand it."""
    lock_path = _setup_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                if time.monotonic() > deadline:
                    raise TimeoutError(
                        f"setup.lock LOCK_EX not acquired within {timeout:.0f}s",
                    ) from exc
                time.sleep(0.05)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


# ── Atomic helpers ───────────────────────────────────────────────


# Every state file under ``~/.config/meeting-scribe`` is owner-private. The
# marker, version counter, and password HMACs all share the same mode - no
# caller has a use case for world-read.


def _atomic_write(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` via tempfile + ``os.replace``.

    Mode is hardcoded to 0o600; do not parameterize. CodeQL flags any taint
    flow into ``os.open``/``os.chmod`` mode arguments - keep this constant.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


# ── State predicates ─────────────────────────────────────────────


def is_setup_complete() -> bool:
    """``True`` when the appliance has finished first-touch setup."""
    return _setup_complete_marker().exists()


def mark_setup_complete() -> None:
    """Write the ``setup-complete`` marker (the "claimed" sentinel)."""
    _atomic_write(_setup_complete_marker(), b"1\n")


def ensure_claimed(*, admin_secret: bytes) -> dict[str, bool]:
    """Idempotently bring the box to a fully-claimed, ready-to-auth state.

    The headless replacement for the retired ``/setup`` wizard. Writes
    whichever of the three auth artifacts is MISSING, leaving any that
    already exist untouched:

      * ``admin-password-hmac`` - HMAC of the *effective* admin password
        (an operator's custom ``admin-login-password`` if set, else the
        deterministic ``DellMeetingAdmin<pin>`` default).
      * ``guest-pin-hmac`` - HMAC of the deterministic 4-digit PIN.
      * ``setup-complete`` - the live "claimed" marker.

    Repair-oriented, NOT short-circuited on the marker: both verifiers
    fail closed when their HMAC file is absent (see
    :func:`verify_admin_password` / :func:`verify_guest_pin`), so a box
    that is marker-complete but lost an HMAC to manual cleanup or a
    partial migration is healed here. Existing HMACs are preserved so a
    custom admin password is never clobbered.

    Returns ``{"admin_hmac": bool, "guest_pin_hmac": bool, "marker": bool}``
    indicating which artifacts were (re)written this call.
    """
    written = {"admin_hmac": False, "guest_pin_hmac": False, "marker": False}
    with _ex_lock():
        if _read_text(_admin_password_hmac_path()) is None:
            pw = _effective_admin_password()
            admin_hmac = _hmac.new(admin_secret, pw.encode("utf-8"), "sha256").hexdigest()
            _atomic_write(_admin_password_hmac_path(), admin_hmac.encode("utf-8"))
            written["admin_hmac"] = True
        if _read_text(_guest_pin_hmac_path()) is None:
            pin = _mint_guest_pin()
            pin_hmac = _hmac.new(admin_secret, pin.encode("utf-8"), "sha256").hexdigest()
            _atomic_write(_guest_pin_hmac_path(), pin_hmac.encode("utf-8"))
            written["guest_pin_hmac"] = True
        if not _setup_complete_marker().exists():
            _atomic_write(_setup_complete_marker(), b"1\n")
            written["marker"] = True
    if any(written.values()):
        logger.info("ensure_claimed: wrote %s", sorted(k for k, v in written.items() if v))
    return written


def auth_version() -> int:
    """Integer ``auth-version``; defaults to 1. Participates in
    ``CookieSigner`` HKDF info so a bump invalidates every existing
    cookie. Recovery + factory reset bump."""
    raw = _read_text(_auth_version_path())
    if not raw:
        return 1
    try:
        return int(raw.strip())
    except ValueError:
        return 1


def bump_auth_version() -> int:
    new = auth_version() + 1
    _atomic_write(_auth_version_path(), f"{new}\n".encode())
    return new


def bump_auth_version_and_rotate() -> int:
    """Bump ``auth-version`` AND rotate the live admin cookie signer.

    Called only from ``factory_reset`` - the explicit "wipe
    everything" UX action. Bumping the version on disk is enough for
    fresh sign-ins (every new cookie picks up the new version), but
    in-flight admin WebSockets keep their pre-bump cookie until the
    connection drops naturally. Re-deriving the global signer here
    rejects those pre-bump cookies on the very next verify call,
    bouncing both browser tabs the wizard's hardware verification
    step expects.
    """
    new = bump_auth_version()
    # Local import: ``runtime.state`` imports setup_state at module
    # load to read the version, so a top-level import here would
    # cycle.
    from meeting_scribe.runtime import state as _state
    from meeting_scribe.terminal.auth import derive_cookie_subkey

    admin_secret = getattr(_state, "_terminal_admin_secret", None)
    signer = getattr(_state, "_terminal_cookie_signer", None)
    boot_id = getattr(_state, "boot_session_id", b"")
    if admin_secret is not None and signer is not None and boot_id:
        new_subkey = derive_cookie_subkey(
            admin_secret.secret,
            boot_id,
            new,
        )
        signer.rotate_secret(new_subkey)
    return new


# ── Credential minting ───────────────────────────────────────────


def _mint_admin_password() -> str:
    """Memorable, deterministic admin password tied to the SSID
    suffix. Format: ``DellMeetingAdmin<NNNN>`` where ``<NNNN>`` is
    the same 4-digit appliance pin baked into the SSID name.

    The admin password is NOT a security secret in the traditional
    sense - anyone in Wi-Fi range can guess it from the SSID. Its
    job is to be memorable for the demo operator (one phrase, plus
    "the same number"). Real protection comes from the appliance's
    AP-only network surface and the cookie-signed admin session.
    """
    from meeting_scribe.cli._common import appliance_pin

    return f"DellMeetingAdmin{appliance_pin()}"


_ADMIN_PW_MIN = 8
_ADMIN_PW_MAX = 63
_OS_ADMIN_USER = "delladmin"


def is_valid_admin_password(candidate: object) -> bool:
    """8-63 printable-ASCII chars (no control bytes, no whitespace edges)."""
    if not isinstance(candidate, str):
        return False
    if not (_ADMIN_PW_MIN <= len(candidate) <= _ADMIN_PW_MAX):
        return False
    return all(32 <= ord(c) <= 126 for c in candidate)


def _effective_admin_password() -> str:
    """The admin login password actually in force: the operator's custom
    value (from the 0600 file) if set, else the deterministic default.

    Single source of truth for every consumer - ``/auth`` verification
    material, the admin UI reveal, the local CLI auto-auth, and
    ``appliance show``."""
    custom = _read_text(_admin_login_password_path())
    if custom:
        custom = custom.strip()
        if custom:
            return custom
    return _mint_admin_password()


def has_custom_admin_password() -> bool:
    """True when an operator-set password overrides the default."""
    custom = _read_text(_admin_login_password_path())
    return bool(custom and custom.strip())


def _rotate_os_admin_password(plaintext: str) -> None:
    """Rotate the OS ``delladmin`` account password so ``ssh
    delladmin@<ip>`` keeps matching the web login (one shared secret).

    Best-effort but loud: raises ``OSError`` if ``chpasswd`` fails so the
    caller can surface a half-rotation instead of silently leaving SSH on
    the old password. On a dev box without the account / sudoers entry
    this will raise - callers decide whether that's fatal."""
    import subprocess

    proc = subprocess.run(
        ["sudo", "-n", "chpasswd"],  # noqa: S607
        input=f"{_OS_ADMIN_USER}:{plaintext}\n",
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        raise OSError(
            f"chpasswd for {_OS_ADMIN_USER} failed rc={proc.returncode}: "
            f"{(proc.stderr or '').strip()[:200]}"
        )


def set_admin_login_password(new_password: str, *, admin_secret: bytes) -> None:
    """Set a custom admin login password - rotates web + OS SSH together.

    Writes the 0600 plaintext file (for display + CLI auto-auth), rewrites
    the verification HMAC (so ``verify_admin_password`` accepts it
    immediately), and rotates the OS ``delladmin`` password so SSH stays
    in sync. Raises ``ValueError`` on an invalid password; propagates
    ``OSError`` if the OS rotation fails (after the web side is already
    updated - surfaced loudly rather than left half-done silently)."""
    if not is_valid_admin_password(new_password):
        raise ValueError(
            f"admin password must be {_ADMIN_PW_MIN}-{_ADMIN_PW_MAX} printable ASCII chars"
        )
    with _ex_lock():
        admin_hmac = _hmac.new(admin_secret, new_password.encode("utf-8"), "sha256").hexdigest()
        _atomic_write(_admin_password_hmac_path(), admin_hmac.encode("utf-8"))
        _atomic_write(_admin_login_password_path(), new_password.encode("utf-8"))
    # OS rotation last - if it raises, the web side is already updated and
    # the caller reports the SSH-rotation failure explicitly.
    _rotate_os_admin_password(new_password)


def clear_admin_login_password(*, admin_secret: bytes) -> None:
    """Revert to the deterministic default password (web + OS SSH).

    Deletes the custom 0600 file, rewrites the HMAC to the default, and
    rotates the OS ``delladmin`` password back to the default. Used by
    ``factory_reset`` so a re-deployed box never re-exposes the prior
    operator's custom credential. OS-rotation failures are swallowed
    (logged) - a reset must not abort because the OS account is absent on
    a dev image."""
    _force_unlink(_admin_login_password_path())
    default_pw = _mint_admin_password()
    default_hmac = _hmac.new(admin_secret, default_pw.encode("utf-8"), "sha256").hexdigest()
    _atomic_write(_admin_password_hmac_path(), default_hmac.encode("utf-8"))
    try:
        _rotate_os_admin_password(default_pw)
    except OSError as exc:
        logger.warning("clear_admin_login_password: OS rotation skipped: %s", exc)


def _mint_guest_pin() -> str:
    """4 decimal digits derived deterministically from the
    appliance ID. Same as the SSID's 4-digit suffix - attendees
    see ``Dell Meeting 4239`` and type ``4239`` as the PIN, no
    second thing to remember.

    Not random per-setup, but: the PIN is NOT a security boundary
    on its own (it's derivable from the public SSID); application-
    layer auth (admin password, plus PIN gating of the live view)
    is what protects sensitive operations.
    """
    from meeting_scribe.cli._common import appliance_pin

    return appliance_pin()


# ── Credential verification ─────────────────────────────────────


def verify_admin_password(candidate: str, *, admin_secret: bytes) -> bool:
    """Constant-time-compare ``candidate`` against the persisted
    ``admin-password-hmac``. Returns ``False`` when the file is
    missing so callers can return a generic "password does not
    match" without leaking which condition fired (pre-setup vs
    bad password).

    HMAC-SHA256 (not Argon2/scrypt/bcrypt) is INTENTIONAL here. The
    v1.0 demo-appliance threat model deliberately exposes the admin
    password to anyone in WiFi range - it's deterministically derived
    from the SSID's 4-digit suffix as ``DellMeetingAdmin<NNNN>``, and
    that derivation is documented on the wizard page. The HMAC on
    disk is keyed by the master ``admin-secret`` and protects against
    a stolen-disk-image scenario where someone reads the file
    contents but doesn't have the master key. A password-hashing KDF
    would add no security here - the keyspace is 10000 candidates,
    trivially brute-forceable regardless of hash speed, and the
    password is already public to anyone who can read the SSID. See
    the user-direction header in the sunny-seeking-pebble plan.
    """
    candidate = (candidate or "").strip()
    if not candidate:
        return False
    stored = _read_text(_admin_password_hmac_path())
    if stored is None:
        return False
    expected = _hmac.new(admin_secret, candidate.encode("utf-8"), "sha256").hexdigest()
    return _hmac.compare_digest(stored.strip(), expected)


def verify_guest_pin(candidate: str, *, admin_secret: bytes) -> bool:
    """Constant-time-compare ``candidate`` against the persisted
    ``guest-pin-hmac``. Returns ``False`` when the file is missing
    so callers can return a generic "code does not match" without
    leaking which condition fired."""
    candidate = (candidate or "").strip()
    if not candidate or not candidate.isdigit() or len(candidate) != 4:
        return False
    stored = _read_text(_guest_pin_hmac_path())
    if stored is None:
        return False
    expected = _hmac.new(admin_secret, candidate.encode("utf-8"), "sha256").hexdigest()
    return _hmac.compare_digest(stored.strip(), expected)


# ── factory_reset ───────────────────────────────────────────────


def factory_reset(*, regenerate_secrets: Callable[[], None] | None = None) -> None:
    """Atomic reset for re-deployment.

      1. Bump ``auth-version`` (invalidates every existing cookie).
      2. Remove the ``setup-complete`` marker.
      3. Remove the LIVE HMACs (admin-password, guest-pin) + any custom
         ``admin-login-password`` so the prior operator's credential is
         never re-exposed.
      4. Also clear any legacy ``recovery-code-hmac`` left behind by an
         older deploy (the recovery flow was retired; the file is
         otherwise unreachable but may linger on disk).
      5. Optional ``regenerate_secrets`` callback for future use.

    After reset, the next daemon boot re-runs :func:`ensure_claimed`,
    which re-mints the deterministic HMACs + marker - the box returns
    fully live with zero touch (the reset paths persist
    ``wifi_mode="admin"`` so the AP comes back up).

    Some on-disk state may be owned by root (e.g. when written by a
    sudo'd CLI invocation); ``_force_unlink`` falls back to a sudo-rm
    via the existing sudoers fragment if a user-mode unlink hits
    PermissionError.
    """
    with _ex_lock():
        bump_auth_version_and_rotate()
        with contextlib.suppress(FileNotFoundError):
            _setup_complete_marker().unlink()
        for f in (
            _admin_password_hmac_path(),
            _guest_pin_hmac_path(),
            # A custom admin login password is reset-sensitive: a
            # re-deployed box must NOT re-expose the prior operator's
            # credential. Remove it so the next setup uses the freshly
            # derived default.
            _admin_login_password_path(),
            _state_dir() / "recovery-code-hmac",
        ):
            _force_unlink(f)
        # Restore the OS ``delladmin`` password to the deterministic
        # default so SSH matches the post-reset default web password.
        # Best-effort - never abort a reset over a missing OS account.
        try:
            _rotate_os_admin_password(_mint_admin_password())
        except OSError as exc:
            logger.warning("factory_reset: OS password restore skipped: %s", exc)
        if regenerate_secrets is not None:
            try:
                regenerate_secrets()
            except Exception as exc:
                logger.exception(
                    "factory_reset: regenerate_secrets raised: %s",
                    exc,
                )


def _force_unlink(path: Path) -> None:
    """Unlink ``path``; fall back to ``sudo -n rm -f`` if the
    user-mode unlink can't (PermissionError because the file was
    written by a sudo'd process). No-op if the file doesn't
    exist."""
    if not path.exists():
        return
    try:
        path.unlink()
        return
    except PermissionError:
        pass
    import subprocess

    subprocess.run(  # noqa: S603
        ["sudo", "-n", "rm", "-f", str(path)],  # noqa: S607
        capture_output=True,
        timeout=5,
        check=False,
    )
