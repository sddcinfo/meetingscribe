"""Unit tests for the real ``wifi_wan.wan_status`` payload builder.

Split from test_admin_wan_api.py (file-size ceiling): those tests mock
``wan_status`` wholesale to exercise the admin routes; these exercise the
builder itself with its probe seams patched.
"""

from __future__ import annotations


def test_wan_status_builder_names_the_ap_profile(monkeypatch) -> None:
    """The REAL ``wan_status`` builder carries ``ap.ssid`` (the fixed
    ``Dell Meeting <pin>`` convention from ``wifi._admin_ssid``), so the :4443
    console can name the serving hotspot instead of showing only channel +
    clients."""
    import asyncio

    from meeting_scribe import wifi, wifi_wan
    from meeting_scribe.server_support import settings_store

    async def _false(*_a, **_k):
        return False

    async def _none(*_a, **_k):
        return None

    monkeypatch.setattr(wifi_wan, "_iface_link_up", _false)
    monkeypatch.setattr(wifi_wan, "_iface_v4_lease", _none)
    monkeypatch.setattr(wifi_wan, "_active_connection_name", _none)
    monkeypatch.setattr(wifi_wan, "_read_route_metric", _none)
    monkeypatch.setattr(wifi_wan, "_default_route_iface", _none)
    monkeypatch.setattr(settings_store, "_effective_wan_active_profile_id", lambda: None)
    monkeypatch.setattr(settings_store, "_effective_wan_prefer_sta", lambda: False)

    async def _channel():
        return 44

    async def _stations():
        return 2

    monkeypatch.setattr(wifi, "runtime_ap_channel", _channel)
    monkeypatch.setattr(wifi, "runtime_ap_station_count", _stations)
    monkeypatch.setattr(wifi, "_admin_ssid", lambda: "Dell Meeting 9416")

    status = asyncio.run(wifi_wan.wan_status())
    assert status["ap"]["ssid"] == "Dell Meeting 9416"
    assert status["ap"]["channel"] == 44
