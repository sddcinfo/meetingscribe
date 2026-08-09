"""SCRIBE_NET_DISABLE_ADMIN releases the net daemon's :4443 admin listener."""

from __future__ import annotations

from meeting_scribe.net_daemon import http_server


def test_admin_disabled_flag(monkeypatch):
    monkeypatch.delenv("SCRIBE_NET_DISABLE_ADMIN", raising=False)
    assert http_server._admin_disabled() is False
    monkeypatch.setenv("SCRIBE_NET_DISABLE_ADMIN", "1")
    assert http_server._admin_disabled() is True


def test_build_listeners_skips_admin_when_disabled(monkeypatch):
    fake = []
    monkeypatch.setattr(http_server, "_bind_with_retry", lambda host, port: f"sock:{host}:{port}")
    monkeypatch.setenv("SCRIBE_NET_DISABLE_ADMIN", "1")
    captive, admin = http_server.build_listeners()
    assert captive and admin == []  # captive :80 stays, :4443 admin released
    _ = fake


def test_build_listeners_binds_admin_by_default(monkeypatch):
    monkeypatch.setattr(http_server, "_bind_with_retry", lambda host, port: f"sock:{host}:{port}")
    monkeypatch.delenv("SCRIBE_NET_DISABLE_ADMIN", raising=False)
    captive, admin = http_server.build_listeners()
    assert len(captive) == 1 and len(admin) == 1
