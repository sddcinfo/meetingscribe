"""Direct tests for verify_guest_cookie (the guest-scope request gate).

This HMAC+expiry+clock-skew check was previously only ever MOCKED in caller
tests, so its branches (expiry, the future-cookie skew guard, tamper, malformed)
had no direct coverage, unlike the parallel admin CookieSigner.verify. It admits
guest-scope requests on an open AP, so a regression in the skew/expiry logic
would ship green. These exercise the real function.
"""

from __future__ import annotations

import hmac
import time

import pytest

from meeting_scribe.routes import guest_auth
from meeting_scribe.terminal.auth import AdminSecretStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    s = AdminSecretStore.load_or_create(tmp_path / "admin-secret")
    monkeypatch.setattr(guest_auth, "_admin_secret_store", lambda: s)
    return s


def _craft(store, *, issued: int, nonce: str = "deadbeef") -> str:
    """A correctly-signed cookie with a chosen issued time (for expiry/skew)."""
    subkey = guest_auth._guest_subkey(store.secret)
    sig = hmac.new(subkey, f"{issued}|{nonce}".encode(), "sha256").hexdigest()
    return f"{issued}.{nonce}.{sig}"


def test_valid_cookie_verifies(store):
    assert guest_auth.verify_guest_cookie(guest_auth._sign_guest_cookie(store.secret)) is True


def test_expired_cookie_rejected(store):
    old = int(time.time()) - guest_auth.GUEST_COOKIE_TTL - 100
    assert guest_auth.verify_guest_cookie(_craft(store, issued=old)) is False


def test_future_dated_cookie_rejected(store):
    future = int(time.time()) + 3600  # well past the 5s skew tolerance
    assert guest_auth.verify_guest_cookie(_craft(store, issued=future)) is False


def test_tampered_signature_rejected(store):
    issued, nonce, sig = guest_auth._sign_guest_cookie(store.secret).split(".")
    assert guest_auth.verify_guest_cookie(f"{issued}.{nonce}.{'0' * len(sig)}") is False


def test_wrong_secret_rejected(store, tmp_path, monkeypatch):
    cookie = guest_auth._sign_guest_cookie(store.secret)
    other = AdminSecretStore.load_or_create(tmp_path / "other-secret")
    monkeypatch.setattr(guest_auth, "_admin_secret_store", lambda: other)
    assert guest_auth.verify_guest_cookie(cookie) is False


@pytest.mark.parametrize(
    "value",
    [None, "", "only.two", "a.b.c.d", "notanint.nonce.sig", "..", "123..sig"],
)
def test_malformed_cookie_rejected(store, value):
    assert guest_auth.verify_guest_cookie(value) is False
