"""Shared admin-cookie signer bootstrap.

The ``scribe_admin`` cookie's HMAC subkey is derived from THREE
persistent inputs living under ``~/.config/meeting-scribe/``:

  - ``admin-secret`` - the master appliance secret (32-byte hex)
  - ``session-salt`` - per-boot persistent salt (32 bytes raw)
  - ``auth-version`` - factory-reset counter (small int)

Because all three are file-backed and SHARED between processes, the
``meeting-scribe.service`` and ``meeting-scribe-net.service`` units
can independently derive the SAME subkey → a cookie minted on
``:443`` validates on ``:8443`` and vice versa (single sign-on).

This module is the single place both processes call to wire up the
``state._terminal_cookie_signer``. ``server.py``'s import-time block
that used to do this inline now delegates here. Tests can rebuild
the signer mid-run via ``configure_admin_signer(reset=True)``.
"""

from __future__ import annotations

import logging
import os
import secrets as _secrets
from pathlib import Path

from meeting_scribe.runtime import state
from meeting_scribe.terminal.auth import (
    AdminSecretStore,
    CookieSigner,
    derive_cookie_subkey,
)

logger = logging.getLogger(__name__)


def _session_salt_path() -> Path:
    """Resolve the per-appliance session-salt file location.

    Honours ``MEETING_SCRIBE_SESSION_SALT_PATH`` (used by tests + dev
    sidecars to redirect into a tmp dir). Default is the canonical
    ``~/.config/meeting-scribe/session-salt``.
    """
    override = os.environ.get("MEETING_SCRIBE_SESSION_SALT_PATH")
    if override:
        return Path(override)
    return Path.home() / ".config" / "meeting-scribe" / "session-salt"


def _load_or_create_session_salt() -> bytes:
    """Read the persistent session salt; create it on first boot.

    Single-source-of-truth for ``state.boot_session_id``. Both the
    main service and the net daemon call this - first writer wins,
    second reads the value the first wrote.
    """
    path = _session_salt_path()
    if path.exists():
        data = path.read_bytes()
        if len(data) >= 16:
            return data
    # Create. Mode 0o600. Per-PID tmp+rename so two processes racing
    # on the FIRST boot don't truncate each other.
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    raw = _secrets.token_bytes(32)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
    finally:
        os.close(fd)
    try:
        os.replace(tmp, path)
    except FileNotFoundError:
        # Racing process beat us to it; theirs is now at the path.
        if path.exists():
            return path.read_bytes()
        raise
    # Re-read in case a racing process wrote a different value into
    # the same path between our os.replace and now.
    if path.exists():
        data = path.read_bytes()
        if len(data) >= 16:
            return data
    return raw


def configure_admin_signer(*, reset: bool = False) -> CookieSigner:
    """Install ``state._terminal_cookie_signer`` (idempotent).

    Both the main FastAPI app's import-time block and the network
    daemon's startup call this. The persistent session salt + admin
    secret + auth_version make the subkey deterministic per
    appliance per factory-reset epoch, so both processes derive the
    same value and validate each other's cookies.

    ``reset=True`` forces re-derivation even when a signer is already
    installed - useful for tests that rotate the auth_version mid-run.
    """
    if not reset and getattr(state, "_terminal_cookie_signer", None) is not None:
        return state._terminal_cookie_signer  # type: ignore[return-value]

    # Load (or create) the persistent admin secret.
    if getattr(state, "_terminal_admin_secret", None) is None or reset:
        state._terminal_admin_secret = AdminSecretStore.load_or_create()

    # Load (or create) the persistent session salt. NB: ``boot_session_id``
    # defaults to empty bytes (``b""``), not None, so an ``is None`` guard here
    # never fires - the salt would never be created/persisted and the signer
    # would fall back to an empty salt. Any peer that derives its subkey from
    # the on-disk salt (the net daemon, the customer-flow validator) then
    # computes a different key and its cookies fail to verify (HTTP 401). Treat
    # a falsy (empty) value as "unset" so the salt is actually created.
    if not getattr(state, "boot_session_id", None) or reset:
        state.boot_session_id = _load_or_create_session_salt()

    # Lazy import: avoid pulling setup_state at module-import time.
    from meeting_scribe import setup_state as _setup_state

    subkey = derive_cookie_subkey(
        state._terminal_admin_secret.secret,
        state.boot_session_id,
        _setup_state.auth_version(),
    )
    # Cookie revocation only works in-process. The daemon and main
    # service each have their own ``_revoked_sessions`` set; a cookie
    # revoked in one is still valid in the other until expiry or
    # factory_reset. Acceptable tradeoff for V1 - operators see the
    # same UI either way, and active session revocation is the rare
    # case.
    if not hasattr(state, "_revoked_sessions"):
        state._revoked_sessions = set()
    state._terminal_cookie_signer = CookieSigner(
        secret=subkey,
        is_revoked=lambda sid: sid in state._revoked_sessions,
    )
    logger.info("admin cookie signer ready (shared realm; subkey derived from persistent salts)")
    return state._terminal_cookie_signer
