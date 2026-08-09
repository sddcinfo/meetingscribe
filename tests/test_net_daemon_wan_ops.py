"""SCRIBE_NET_WAN_OPS gates the loopback-only WAN ops listener.

During the :4443 cutover the standalone admin console reverse-proxies WAN ops to
the net daemon, which keeps the live STA/AP/portal state. The listener binds
127.0.0.1 only (no TLS); the loopback bind is the trust boundary.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from meeting_scribe.net_daemon import admin_app, http_server


def test_wan_ops_disabled_by_default(monkeypatch):
    monkeypatch.delenv("SCRIBE_NET_WAN_OPS", raising=False)
    assert http_server._wan_ops_enabled() is False


def test_wan_ops_enabled_flag(monkeypatch):
    monkeypatch.setenv("SCRIBE_NET_WAN_OPS", "1")
    assert http_server._wan_ops_enabled() is True


def test_build_wan_ops_listener_skips_when_disabled(monkeypatch):
    monkeypatch.delenv("SCRIBE_NET_WAN_OPS", raising=False)
    assert http_server.build_wan_ops_listener() == []


def test_build_wan_ops_listener_binds_loopback_when_enabled(monkeypatch):
    seen = {}

    def fake_bind(host, port):
        seen["host"] = host
        seen["port"] = port
        return f"sock:{host}:{port}"

    monkeypatch.setattr(http_server, "_bind_with_retry", fake_bind)
    monkeypatch.setenv("SCRIBE_NET_WAN_OPS", "1")
    socks = http_server.build_wan_ops_listener()
    assert socks == ["sock:127.0.0.1:4480"]
    assert seen == {"host": "127.0.0.1", "port": 4480}


def test_wan_ops_app_healthz_no_auth():
    client = TestClient(admin_app.build_wan_ops_app())
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["surface"] == "net-daemon-wan-ops"


def test_wan_ops_app_serves_admin_wan_routes():
    # The admin_wan router is mounted (its paths are registered on the app).
    app = admin_app.build_wan_ops_app()
    paths = {r.path for r in app.routes}
    assert "/api/admin/wan/status" in paths


def test_wan_ops_app_serves_admin_warp_routes():
    # WARP egress is wgcf; the :4443 console reverse-proxies /api/admin/warp/*
    # here (the native Zero Trust route is gone), so the WAN-ops loopback app
    # MUST mount admin_warp or every proxied warp call 404s.
    app = admin_app.build_wan_ops_app()
    paths = {r.path for r in app.routes}
    assert "/api/admin/warp/status" in paths
    assert "/api/admin/warp/license" in paths
