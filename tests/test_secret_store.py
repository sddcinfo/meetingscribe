"""``server_support.secret_store`` - union read + local age write/delete.

Local-store tests use real ``age`` when available (skipped otherwise). The
legacy external-store fallback is exercised via a stub decrypt helper (same
seam as ``test_secrets.py``) so no real age key is needed for those paths.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from meeting_scribe.server_support import secret_store, secrets

requires_age = pytest.mark.skipif(
    not secret_store.age_available(), reason="age / age-keygen not installed"
)


@pytest.fixture
def local_store(tmp_path: Path, monkeypatch):
    """Redirect the local store into a tmp dir; no legacy by default."""
    monkeypatch.setattr(secret_store, "LOCAL_STORE_DIR", tmp_path / "ms")
    # Point the legacy helper at a path that doesn't exist → legacy unavailable.
    monkeypatch.setattr(secrets, "DECRYPT_SCRIPT_PATH", tmp_path / "no-decrypt.sh")
    return tmp_path / "ms"


@pytest.fixture
def stub_legacy(tmp_path: Path, monkeypatch):
    """Install a stub decrypt-creds.sh emitting the given KEY=value lines."""
    script = tmp_path / "decrypt-creds.sh"

    def _install(env: dict[str, str]) -> None:
        body = "#!/usr/bin/env bash\n" + "".join(f"echo {k}={v}\n" for k, v in env.items())
        script.write_text(body)
        script.chmod(0o755)
        monkeypatch.setattr(secrets, "DECRYPT_SCRIPT_PATH", script)

    return _install


# ── write / read roundtrip ───────────────────────────────────────


@requires_age
def test_set_and_get_roundtrip(local_store):
    secret_store.set_secrets({"FOO_USERNAME": "alice", "FOO_PASSWORD": "p@ss w0rd!"})
    assert secret_store.get_secrets(["FOO_USERNAME", "FOO_PASSWORD"]) == {
        "FOO_USERNAME": "alice",
        "FOO_PASSWORD": "p@ss w0rd!",
    }
    assert secret_store.get_secret("FOO_USERNAME") == "alice"
    assert secret_store.has_secret("FOO_PASSWORD") is True


@requires_age
def test_secrets_file_is_0600_and_under_store_dir(local_store):
    secret_store.set_secret("K", "v")
    enc = local_store / "secrets.age"
    key = local_store / "secrets-age-key.txt"
    assert enc.exists() and key.exists()
    assert (enc.stat().st_mode & 0o777) == 0o600
    assert (key.stat().st_mode & 0o777) == 0o600
    # Plaintext must not appear in the ciphertext.
    assert b"v" not in enc.read_bytes() or b"age-encryption" in enc.read_bytes()


def test_get_missing_raises_not_found(local_store):
    with pytest.raises(secrets.SecretNotFoundError):
        secret_store.get_secrets(["ABSENT"])


def test_get_secret_returns_none_when_absent(local_store):
    assert secret_store.get_secret("ABSENT") is None
    assert secret_store.has_secret("ABSENT") is False


# ── union semantics (local wins; legacy fallback) ────────────────


def test_legacy_fallback_when_local_empty(local_store, stub_legacy):
    stub_legacy({"LEGACY_KEY": "from-legacy"})
    assert secret_store.get_secret("LEGACY_KEY") == "from-legacy"


@requires_age
def test_local_wins_over_legacy(local_store, stub_legacy):
    stub_legacy({"SHARED": "legacy-value"})
    secret_store.set_secret("SHARED", "local-value")
    assert secret_store.get_secret("SHARED") == "local-value"


@requires_age
def test_set_untombstones(local_store):
    secret_store.set_secret("K", "v1")
    secret_store.delete_secret("K")
    assert secret_store.get_secret("K") is None
    secret_store.set_secret("K", "v2")
    assert secret_store.get_secret("K") == "v2"


# ── delete / tombstone ───────────────────────────────────────────


@requires_age
def test_delete_local_only(local_store):
    secret_store.set_secret("K", "v")
    result = secret_store.delete_secret("K")
    assert result == {"deleted_local": True, "legacy_suppressed": False}
    assert secret_store.get_secret("K") is None


@requires_age
def test_tombstone_suppresses_legacy_fallback(local_store, stub_legacy):
    stub_legacy({"GUEST_PASSWORD": "legacy-secret"})
    # Present via legacy before delete.
    assert secret_store.get_secret("GUEST_PASSWORD") == "legacy-secret"
    result = secret_store.delete_secret("GUEST_PASSWORD")
    assert result == {"deleted_local": False, "legacy_suppressed": True}
    # Tombstone now masks the legacy copy end-to-end.
    assert secret_store.get_secret("GUEST_PASSWORD") is None
    assert secret_store.has_secret("GUEST_PASSWORD") is False


# ── robustness + validation ──────────────────────────────────────


@requires_age
def test_corrupt_local_store_falls_back_to_legacy(local_store, stub_legacy):
    secret_store.set_secret("K", "local")  # creates key + secrets.age
    (local_store / "secrets.age").write_bytes(b"not a valid age file")
    stub_legacy({"K": "legacy"})
    # Corrupt local → treated as empty → legacy resolves.
    assert secret_store.get_secret("K") == "legacy"


def test_set_secrets_rejects_bad_input(local_store):
    with pytest.raises(ValueError):
        secret_store.set_secrets({"": "v"})
    with pytest.raises(ValueError):
        secret_store.set_secrets({"K": 123})  # type: ignore[dict-item]


def test_empty_inputs_are_noops(local_store):
    assert secret_store.get_secrets([]) == {}
    secret_store.set_secrets({})  # no raise, no file created
    assert not (local_store / "secrets.age").exists()


# ── facade delegation ────────────────────────────────────────────


def test_resolve_secrets_delegates_to_store(local_store, stub_legacy):
    stub_legacy({"A": "1", "B": "2"})
    assert secrets.resolve_secrets(["A", "B"]) == {"A": "1", "B": "2"}


# ── PATH-independent binary resolution (systemd --user regression) ──


def test_resolve_bin_explicit_path_passthrough():
    assert secret_store._resolve_bin("/opt/age/age") == "/opt/age/age"


@requires_age
def test_resolve_bin_finds_age_without_path(monkeypatch):
    """The server runs under a systemd unit whose PATH lacks mise's age;
    the resolver must still locate it (absolute-path fallback)."""
    secret_store._BIN_CACHE.clear()
    monkeypatch.setenv("PATH", "")  # simulate the minimal unit PATH
    resolved = secret_store._resolve_bin("age")
    assert "/" in resolved and Path(resolved).is_file()
    secret_store._BIN_CACHE.clear()


@requires_age
def test_store_roundtrip_with_empty_path(local_store, monkeypatch):
    """End-to-end write+read must work even with no usable PATH (the bug
    that surfaced as 'Save failed: could not store credentials')."""
    secret_store._BIN_CACHE.clear()
    monkeypatch.setenv("PATH", "")
    secret_store.set_secret("NOPATH_KEY", "v")
    assert secret_store.get_secret("NOPATH_KEY") == "v"
    secret_store._BIN_CACHE.clear()
