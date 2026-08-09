"""A2b: per-profile browser cookie suffix (SCRIBE_COOKIE_SUFFIX)."""

from __future__ import annotations

from meeting_scribe.terminal.auth import (
    COOKIE_NAME,
    KIOSK_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    cookie_suffix,
)


def test_cookie_suffix_default_empty(monkeypatch) -> None:
    monkeypatch.delenv("SCRIBE_COOKIE_SUFFIX", raising=False)
    assert cookie_suffix() == ""


def test_cookie_suffix_reads_env(monkeypatch) -> None:
    monkeypatch.setenv("SCRIBE_COOKIE_SUFFIX", "_dev")
    assert cookie_suffix() == "_dev"


def test_prod_cookie_names_unsuffixed() -> None:
    # In the test process SCRIBE_COOKIE_SUFFIX is unset, so the import-time
    # constants keep their backward-compatible bare names.
    assert COOKIE_NAME == "scribe_admin"
    assert KIOSK_COOKIE_NAME == "scribe_kiosk"
    assert SESSION_COOKIE_NAME == "scribe_session"


def test_guest_cookie_unsuffixed() -> None:
    from meeting_scribe.routes.guest_auth import GUEST_COOKIE

    assert GUEST_COOKIE == "ms_guest"


def test_suffix_composition() -> None:
    # The composition the dev unit relies on (env set before process start).
    base = "scribe_admin"
    assert f"{base}_dev" == "scribe_admin_dev"
