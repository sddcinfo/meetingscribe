"""Auth-surface tests for the screen-streaming routes + wiring.

Focus on the security-critical gates (loopback-only source listener, the
shared-secret check, the CSP loopback entry) and the new config fields,
exercising the importable helpers directly rather than spinning a full
WebSocket round-trip (that is covered by the browser e2e).
"""

from __future__ import annotations

import types

from meeting_scribe.routes import screen


def _ws(server, client=("127.0.0.1", 55555)):
    """Minimal WebSocket stand-in exposing just the ASGI scope."""
    return types.SimpleNamespace(scope={"server": server, "client": client})


# -- loopback listener gate (keeps the source route off the AP) --


def test_kiosk_listener_accepts_loopback_on_kiosk_port():
    assert screen._on_kiosk_listener(_ws(("127.0.0.1", screen._KIOSK_PORT))) is True


def test_kiosk_listener_rejects_public_listener():
    ws = _ws(("0.0.0.0", 443), client=("10.42.0.50", 4444))
    assert screen._on_kiosk_listener(ws) is False


def test_kiosk_listener_rejects_wrong_port():
    assert screen._on_kiosk_listener(_ws(("127.0.0.1", 443))) is False


def test_kiosk_listener_rejects_remote_client_even_on_kiosk_port():
    # A connection that reaches the kiosk port but from an off-host client
    # must still be refused (defence in depth on the scope client host).
    ws = _ws(("127.0.0.1", screen._KIOSK_PORT), client=("10.42.0.50", 4444))
    assert screen._on_kiosk_listener(ws) is False


# -- shared-secret check (the ONLY thing that authorizes the source) --


def test_source_secret_matches(tmp_path, monkeypatch):
    secret_file = tmp_path / "screen-source.key"
    secret_file.write_text("s3cr3t-value\n")
    monkeypatch.setattr(screen, "_SOURCE_SECRET_PATH", str(secret_file))
    assert screen._verify_source_secret("s3cr3t-value") is True
    assert screen._verify_source_secret("nope") is False
    assert screen._verify_source_secret(None) is False
    assert screen._verify_source_secret("") is False
    assert screen._verify_source_secret(123) is False


def test_source_secret_missing_file_denies(tmp_path, monkeypatch):
    monkeypatch.setattr(screen, "_SOURCE_SECRET_PATH", str(tmp_path / "absent"))
    assert screen._verify_source_secret("anything") is False


def test_source_secret_empty_file_denies(tmp_path, monkeypatch):
    secret_file = tmp_path / "screen-source.key"
    secret_file.write_text("   \n")
    monkeypatch.setattr(screen, "_SOURCE_SECRET_PATH", str(secret_file))
    assert screen._verify_source_secret("") is False
    assert screen._verify_source_secret("   ") is False


# -- new config fields --


def test_server_config_screen_fields():
    from meeting_scribe.config import ServerConfig

    cfg = ServerConfig()
    assert cfg.remote_encoder == "nvh264enc"
    assert cfg.screen_source_secret_path.endswith("screen-source.key")
    assert isinstance(cfg.screencast_enabled, bool)
    assert isinstance(cfg.remote_desktop_enabled, bool)
    assert cfg.remote_fps > 0
    assert cfg.remote_bitrate_kbps > 0


# -- CSP loopback connect-src entry (Direction-A kiosk receiver) --


def test_csp_adds_loopback_ws_for_kiosk_listener():
    from meeting_scribe.middlewares import _KIOSK_LISTENER_PORT, _csp_directives

    loopback = " ".join(_csp_directives(f"127.0.0.1:{_KIOSK_LISTENER_PORT}"))
    assert f"ws://127.0.0.1:{_KIOSK_LISTENER_PORT}" in loopback


def test_csp_omits_loopback_ws_for_public_host():
    from meeting_scribe.middlewares import _KIOSK_LISTENER_PORT, _csp_directives

    public = " ".join(_csp_directives("10.42.0.1"))
    assert f"ws://127.0.0.1:{_KIOSK_LISTENER_PORT}" not in public
