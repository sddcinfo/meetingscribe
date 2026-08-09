"""Read/write secret store for meeting-scribe-owned credentials.

Background. Until now meeting-scribe could only *read* secrets, by shelling
out to an external age-decrypt helper (see :mod:`server_support.secrets`).
The only *write* path was an external tool re-encrypting that shared
credentials file. That arrangement does not survive the k3s cutover:
a fresh appliance has no external credential store and no recipients file, and
re-encrypting that file in place would also destroy its comments + drop its
group-write bit.

Resolution: meeting-scribe never writes the external file. This module owns a
small, self-contained, age-encrypted store
(``$XDG_CONFIG_HOME/meeting-scribe/secrets.age``) encrypted to a
meeting-scribe-owned keypair generated on first write. The captive-portal
credential UI writes here.

Read semantics are a **union**: the local store is consulted first, then the
legacy external store (when present) as a fallback, so pre-existing keys still
resolve. Deletes are honoured end-to-end via a per-key **tombstone** in the
local store that suppresses the legacy fallback for that key - necessary
because the legacy store is read-only from here.

Secret hygiene: plaintext is handed to ``age`` over stdin (never argv, never a
plaintext temp file); the ciphertext is written via a temp file + ``os.replace``
at mode 0600; concurrent writers are serialised with a sibling-``.lock`` flock.
"""

from __future__ import annotations

import fcntl
import glob
import json
import logging
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from meeting_scribe.server_support import secrets

logger = logging.getLogger(__name__)

# Exceptions are owned by ``secrets`` so existing callers that catch
# ``secrets.SecretNotFoundError`` / ``secrets.SecretDecryptError`` (e.g.
# ``wifi_wan.portal_login``) keep working unchanged.
SecretNotFoundError = secrets.SecretNotFoundError
SecretDecryptError = secrets.SecretDecryptError


class SecretWriteError(RuntimeError):
    """A write to the local age store failed (keygen / encrypt / IO)."""


# ── Paths (test-overridable) ─────────────────────────────────────
#
# ``LOCAL_STORE_DIR`` is a test seam: set it to a tmp dir to redirect the
# whole store. When ``None`` the dir is resolved from ``XDG_CONFIG_HOME`` so a
# parallel dev instance with its own XDG root keeps its secrets off main's
# (matches ``settings_store``'s convention).
LOCAL_STORE_DIR: Path | None = None

# Binaries - overridable so tests can stub them. ``_resolve_bin`` finds the
# real path even when the launching context's PATH is minimal: the GB10's
# ``age`` is mise-installed and is NOT on a systemd ``--user`` unit's PATH, so
# the long-running server/daemon can't rely on ``shutil.which`` alone. The CLI
# works (mise puts it on PATH); the server needs the absolute-path fallback.
AGE_BIN = "age"
AGE_KEYGEN_BIN = "age-keygen"

_BIN_CACHE: dict[str, str] = {}


def _resolve_bin(name: str) -> str:
    """Resolve an age binary to an absolute path, PATH-independent.

    Order: explicit path (already absolute/relative w/ ``/``) → ``shutil.which``
    → mise install glob → ``/usr/local/bin`` / ``/usr/bin``. Falls back to the
    bare name so the subprocess raises a clear error if genuinely absent.
    """
    if "/" in name:
        return name
    if name in _BIN_CACHE:
        return _BIN_CACHE[name]
    found = shutil.which(name)
    if not found:
        candidates = sorted(
            glob.glob(str(Path.home() / ".local/share/mise/installs/age/*/age" / name)),
            reverse=True,  # highest version first
        )
        candidates += [f"/usr/local/bin/{name}", f"/usr/bin/{name}"]
        for cand in candidates:
            if Path(cand).is_file() and os.access(cand, os.X_OK):
                found = cand
                break
    found = found or name
    _BIN_CACHE[name] = found
    return found


def _store_dir() -> Path:
    if LOCAL_STORE_DIR is not None:
        return LOCAL_STORE_DIR
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "meeting-scribe"


def _secrets_file() -> Path:
    return _store_dir() / "secrets.age"


def _key_file() -> Path:
    return _store_dir() / "secrets-age-key.txt"


def _lock_file() -> Path:
    return _store_dir() / "secrets.age.lock"


# ── age crypto seams (monkeypatchable for hermetic tests) ────────


def _run_age(argv: list[str], *, stdin: str | None = None) -> subprocess.CompletedProcess:
    # Resolve the binary (argv[0]) to an absolute path so it works under a
    # systemd unit whose PATH lacks the mise-installed age.
    argv = [_resolve_bin(argv[0]), *argv[1:]]
    try:
        return subprocess.run(  # noqa: S603
            argv,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        raise SecretWriteError(f"age invocation failed: {exc}") from exc


def _ensure_keypair() -> None:
    """Create the local age identity on first use (mode 0600)."""
    key_path = _key_file()
    if key_path.exists():
        return
    key_path.parent.mkdir(parents=True, exist_ok=True)
    proc = _run_age([AGE_KEYGEN_BIN, "-o", str(key_path)])
    if proc.returncode != 0:
        raise SecretWriteError(f"age-keygen failed: {proc.stderr.strip()[:200]}")
    # age-keygen already writes 0600, but be explicit + survive a stubbed keygen.
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass


def _recipient() -> str:
    """Public recipient string (``age1…``) for the local identity."""
    proc = _run_age([AGE_KEYGEN_BIN, "-y", str(_key_file())])
    if proc.returncode != 0 or not proc.stdout.strip():
        raise SecretWriteError(f"could not derive recipient: {proc.stderr.strip()[:200]}")
    return proc.stdout.strip().splitlines()[-1].strip()


def _encrypt_to_file(payload: str, recipient: str, out_path: Path) -> None:
    """Encrypt ``payload`` (stdin → never argv) to ``out_path``."""
    proc = _run_age([AGE_BIN, "-e", "-r", recipient, "-o", str(out_path)], stdin=payload)
    if proc.returncode != 0:
        raise SecretWriteError(f"age encrypt failed: {proc.stderr.strip()[:200]}")


def _decrypt_file(enc_path: Path) -> str:
    """Decrypt ``enc_path`` with the local identity. Raises on failure."""
    proc = _run_age([AGE_BIN, "-d", "-i", str(_key_file()), str(enc_path)])
    if proc.returncode != 0:
        raise SecretDecryptError(f"age decrypt failed: {proc.stderr.strip()[:200]}")
    return proc.stdout


@contextmanager
def _write_lock() -> Iterator[None]:
    """Serialise concurrent writers via a sibling .lock flock."""
    lock_path = _lock_file()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


# ── Local store read/write ───────────────────────────────────────


def _read_local() -> tuple[dict[str, str], set[str]]:
    """Return ``(secrets, tombstones)`` from the local store.

    Never raises: a missing file → empty; a corrupt/undecryptable file is
    logged and treated as empty so the legacy fallback still functions.
    """
    enc = _secrets_file()
    if not enc.exists() or not _key_file().exists():
        return {}, set()
    try:
        data = json.loads(_decrypt_file(enc))
    except Exception:
        logger.exception("local secret store unreadable; treating as empty")
        return {}, set()
    raw_secrets = data.get("secrets") if isinstance(data, dict) else None
    raw_tombs = data.get("tombstones") if isinstance(data, dict) else None
    secrets_map = {
        k: v for k, v in (raw_secrets or {}).items() if isinstance(k, str) and isinstance(v, str)
    }
    tombstones = {k for k in (raw_tombs or []) if isinstance(k, str)}
    return secrets_map, tombstones


def _write_local(secrets_map: dict[str, str], tombstones: set[str]) -> None:
    """Atomically (re)write the local store, preserving mode 0600."""
    _ensure_keypair()
    recipient = _recipient()
    payload = json.dumps(
        {"secrets": secrets_map, "tombstones": sorted(tombstones)},
        separators=(",", ":"),
    )
    store_dir = _store_dir()
    store_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(store_dir), prefix=".secrets-", suffix=".age.tmp")
    tmp = Path(tmp_name)
    os.close(fd)
    try:
        _encrypt_to_file(payload, recipient, tmp)
        os.chmod(tmp, 0o600)
        # Durability: fsync the file, replace, then fsync the directory.
        f = os.open(str(tmp), os.O_RDONLY)
        try:
            os.fsync(f)
        finally:
            os.close(f)
        os.replace(tmp, _secrets_file())
        dfd = os.open(str(store_dir), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


# ── Legacy (external store) read-only fallback ───────────────────


def _legacy_read_available() -> bool:
    """True iff the legacy decrypt helper exists (k3s/appliance boxes lack it)."""
    try:
        return secrets._resolve_script_path().is_file()
    except OSError:
        return False


def _legacy_get_many(keys: Iterable[str]) -> dict[str, str]:
    """Resolve ``keys`` from the legacy store. ``{}`` when unavailable.

    Propagates ``SecretDecryptError`` when the helper exists but fails, to
    preserve the prior ``resolve_secrets`` contract.
    """
    if not _legacy_read_available():
        return {}
    env_map = secrets._decrypt_store()  # raises SecretDecryptError on failure
    return {k: env_map[k] for k in keys if k in env_map}


# ── Public API ───────────────────────────────────────────────────


def get_secrets(keys: list[str]) -> dict[str, str]:
    """Union read of several keys. Local store wins; legacy is the fallback.

    Tombstoned keys are treated as absent and never fall back to legacy.
    Raises ``SecretNotFoundError`` if any requested key is unresolved, and
    ``SecretDecryptError`` if the legacy helper exists but fails.
    """
    if not keys:
        return {}
    local_secrets, tombstones = _read_local()
    result: dict[str, str] = {}
    needs_legacy: list[str] = []
    for key in keys:
        if key in tombstones:
            continue  # deleted locally → suppress legacy fallback
        if key in local_secrets:
            result[key] = local_secrets[key]
        else:
            needs_legacy.append(key)
    if needs_legacy:
        result.update(_legacy_get_many(needs_legacy))
    missing = [k for k in keys if k not in result]
    if missing:
        raise SecretNotFoundError(f"keys not present in secret store: {', '.join(sorted(missing))}")
    return {k: result[k] for k in keys}


def get_secret(key: str) -> str | None:
    """Return one secret or ``None`` (tombstone-aware; never raises NotFound)."""
    try:
        return get_secrets([key])[key]
    except SecretNotFoundError:
        return None


def has_secret(key: str) -> bool:
    """Cheap presence check across the union (tombstone-aware). Never raises."""
    try:
        return get_secret(key) is not None
    except SecretDecryptError:
        return False


def set_secret(key: str, value: str) -> None:
    set_secrets({key: value})


def set_secrets(mapping: dict[str, str]) -> None:
    """Persist key/value pairs to the local store (clears any tombstones).

    Raises ``ValueError`` for malformed inputs and ``SecretWriteError`` on a
    crypto/IO failure.
    """
    if not mapping:
        return
    for k, v in mapping.items():
        if not isinstance(k, str) or not k:
            raise ValueError(f"invalid secret key: {k!r}")
        if not isinstance(v, str):
            raise ValueError(f"secret value for {k!r} must be a str")
    with _write_lock():
        secrets_map, tombstones = _read_local()
        secrets_map.update(mapping)
        tombstones -= set(mapping)  # writing a key un-tombstones it
        _write_local(secrets_map, tombstones)


def delete_secret(key: str) -> dict[str, bool]:
    """Delete a key from the local store and tombstone it.

    The tombstone suppresses the read-only legacy fallback. Returns
    ``{"deleted_local": bool, "legacy_suppressed": bool}`` so the API can tell
    the operator whether a legacy copy is now being masked.
    """
    with _write_lock():
        secrets_map, tombstones = _read_local()
        deleted_local = secrets_map.pop(key, None) is not None
        legacy_present = False
        try:
            legacy_present = bool(_legacy_get_many([key]))
        except SecretDecryptError:
            legacy_present = False
        tombstones.add(key)
        _write_local(secrets_map, tombstones)
    return {"deleted_local": deleted_local, "legacy_suppressed": legacy_present}


def age_available() -> bool:
    """True iff the local-store crypto can run (for UI/CLI capability hints).

    PATH-independent: uses the same resolver as the crypto calls, so it agrees
    with what the server can actually execute under a minimal systemd PATH.
    """
    for name in (AGE_BIN, AGE_KEYGEN_BIN):
        resolved = _resolve_bin(name)
        if "/" not in resolved or not Path(resolved).is_file():
            return False
    return True
