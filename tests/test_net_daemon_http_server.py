"""``net_daemon.http_server`` - bind/retry semantics + listener composition.

Two architectural guarantees this test pins:

  1. The two listening sockets use ``IP_FREEBIND`` so a transient
     "AP IP not yet on the iface" race during boot doesn't fail the
     daemon. ``boot_reconcile()`` is supposed to make this race
     impossible, but belt-and-braces.

  2. When ``IP_FREEBIND`` doesn't catch the race (some kernel + NM
     edge cases), ``_bind_with_retry()`` retries up to 3 times with a
     1 s backoff. Both transient bind races retry: EADDRNOTAVAIL (the
     AP IP not on the iface yet) and EADDRINUSE (the captive :80 still
     releasing across a splat<->scribe handoff). Genuinely non-race
     errors (EACCES) raise immediately rather than burning the budget.

We don't actually bind 10.42.0.1 in tests (that would need the AP
iface). Instead we monkey-patch the underlying ``_make_tcp_socket``
to simulate the OSError shapes.
"""

from __future__ import annotations

import asyncio
import socket
from typing import ClassVar
from unittest.mock import MagicMock

import pytest

from meeting_scribe.net_daemon import http_server


def test_bind_with_retry_succeeds_first_try(monkeypatch) -> None:
    """Happy path: ``_make_tcp_socket`` returns a socket on the first
    call → no retry, no sleep."""
    fake_sock = MagicMock(spec=socket.socket)
    calls: list[tuple] = []

    def _fake_make(host, port, *, freebind):
        calls.append((host, port, freebind))
        return fake_sock

    monkeypatch.setattr(http_server, "_make_tcp_socket", _fake_make)
    result = http_server._bind_with_retry("10.42.0.1", 80)
    assert result is fake_sock
    assert len(calls) == 1
    # Belt-and-braces: FREEBIND must be set so the AP-IP-not-yet-live
    # window doesn't fail the bind.
    assert calls[0] == ("10.42.0.1", 80, True)


def test_bind_with_retry_retries_eaddrnotavail(monkeypatch) -> None:
    """First two calls raise EADDRNOTAVAIL (errno 99), third succeeds
    → retry returns the eventual socket."""
    fake_sock = MagicMock(spec=socket.socket)
    attempts = {"n": 0}

    def _flaky_make(host, port, *, freebind):
        attempts["n"] += 1
        if attempts["n"] < 3:
            err = OSError(99, "Cannot assign requested address")
            err.errno = 99
            raise err
        return fake_sock

    monkeypatch.setattr(http_server, "_make_tcp_socket", _flaky_make)
    # Patch time.sleep so the test doesn't actually wait 2 seconds.
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda _s: None)
    result = http_server._bind_with_retry("10.42.0.1", 80, attempts=3, backoff_s=0.0)
    assert result is fake_sock
    assert attempts["n"] == 3


def test_bind_with_retry_gives_up_after_n_eaddrnotavail(monkeypatch) -> None:
    """Persistent EADDRNOTAVAIL exhausts the retry budget → raises.

    This is the 'AP genuinely never came up' failure mode - the daemon
    must fail fast so systemd Restart=on-failure cycles us rather
    than hanging forever on a busted radio.
    """

    def _always_eaddrnotavail(host, port, *, freebind):
        err = OSError(99, "Cannot assign requested address")
        err.errno = 99
        raise err

    monkeypatch.setattr(http_server, "_make_tcp_socket", _always_eaddrnotavail)
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda _s: None)
    with pytest.raises(OSError) as exc_info:
        http_server._bind_with_retry("10.42.0.1", 80, attempts=2, backoff_s=0.0)
    assert exc_info.value.errno == 99


def test_bind_with_retry_retries_eaddrinuse_then_succeeds(monkeypatch) -> None:
    """EADDRINUSE (errno 98) is now a RETRYABLE transient race: a captive
    responder (splatfarm-captive) can still be releasing 10.42.0.1:80 across a
    splat<->scribe handoff. First two calls raise EADDRINUSE, third binds.

    This is the fix for the boot-race that permanently killed the net daemon:
    a single transient squatter used to fail fast and trip the systemd
    start-limit, leaving meeting-scribe with no captive for the whole boot.
    """
    fake_sock = MagicMock(spec=socket.socket)
    attempts = {"n": 0}

    def _flaky_inuse(host, port, *, freebind):
        attempts["n"] += 1
        if attempts["n"] < 3:
            err = OSError(98, "Address already in use")
            err.errno = 98
            raise err
        return fake_sock

    monkeypatch.setattr(http_server, "_make_tcp_socket", _flaky_inuse)
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda _s: None)
    result = http_server._bind_with_retry("10.42.0.1", 80, attempts=3, backoff_s=0.0)
    assert result is fake_sock
    assert attempts["n"] == 3


def test_bind_with_retry_gives_up_after_n_eaddrinuse(monkeypatch) -> None:
    """A GENUINELY persistent EADDRINUSE still fails after the retry budget, so
    a real, non-transient squatter is not masked forever - it just no longer
    dies on the first attempt."""
    attempts = {"n": 0}

    def _always_inuse(host, port, *, freebind):
        attempts["n"] += 1
        err = OSError(98, "Address already in use")
        err.errno = 98
        raise err

    monkeypatch.setattr(http_server, "_make_tcp_socket", _always_inuse)
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda _s: None)
    with pytest.raises(OSError) as exc_info:
        http_server._bind_with_retry("10.42.0.1", 80, attempts=2, backoff_s=0.0)
    assert exc_info.value.errno == 98
    assert attempts["n"] == 2


def test_bind_with_retry_no_retry_on_eacces(monkeypatch) -> None:
    """EACCES (errno 13) → permission denied, not race. Bail fast."""
    attempts = {"n": 0}

    def _eacces(host, port, *, freebind):
        attempts["n"] += 1
        err = OSError(13, "Permission denied")
        err.errno = 13
        raise err

    monkeypatch.setattr(http_server, "_make_tcp_socket", _eacces)
    with pytest.raises(OSError) as exc_info:
        http_server._bind_with_retry("10.42.0.1", 80, attempts=5)
    assert exc_info.value.errno == 13
    assert attempts["n"] == 1


def test_build_listeners_returns_two_socket_lists(monkeypatch) -> None:
    """``build_listeners()`` opens BOTH sockets and returns them as
    separate lists (uvicorn binds each to its own server instance).

    Critically, the captive :80 binds the AP IP ONLY while the admin
    :4443 binds 0.0.0.0 (LAN + AP reachable, matching the main
    service's policy in ``server_support.admin_guard``).
    """
    sock_captive = MagicMock(spec=socket.socket, name="captive")
    sock_admin = MagicMock(spec=socket.socket, name="admin")
    seen: list[tuple] = []

    def _fake_make(host, port, *, freebind):
        seen.append((host, port))
        return sock_captive if port == 80 else sock_admin

    monkeypatch.setattr(http_server, "_make_tcp_socket", _fake_make)
    # Normal mode: meeting-scribe owns the radio (no splatfarm claim). Patch
    # explicitly so the test is deterministic on a box that happens to be in
    # splatfarm mode (where /run/splatfarm/radio-claimed exists).
    from meeting_scribe import radio_claim

    monkeypatch.setattr(radio_claim, "splat_owns_radio", lambda: False)
    captive, admin = http_server.build_listeners()
    assert captive == [sock_captive]
    assert admin == [sock_admin]
    # Captive HTTP must be AP-only (phones connected to the AP are
    # the only consumers). Admin HTTPS must be 0.0.0.0 so a LAN
    # operator can reach it when meeting-scribe is down too.
    assert ("10.42.0.1", 80) in seen, "captive must bind AP IP only"
    assert ("0.0.0.0", 4443) in seen, (
        "admin :4443 must bind 0.0.0.0 - matches main service's policy that "
        "the admin cookie HMAC is the gate, not the source IP"
    )
    # Regression guard: 8443 is taken by autosre.dropbox.proxy.
    assert all(p != 8443 for _h, p in seen), (
        "regression: daemon must use 4443, not 8443 (autosre.dropbox.proxy)"
    )


def test_build_listeners_cedes_captive_when_splatfarm_owns_radio(monkeypatch) -> None:
    """Radio mutual-exclusivity (defense in depth): when splatfarm owns the
    shared radio it holds the AP + captive :80, so build_listeners must NOT bind
    10.42.0.1:80 (that EADDRINUSE was the crash-loop). The captive socket list
    comes back empty; run_servers then skips the captive server."""
    seen: list[tuple] = []

    def _fake_make(host, port, *, freebind):
        seen.append((host, port))
        return MagicMock(spec=socket.socket)

    monkeypatch.setattr(http_server, "_make_tcp_socket", _fake_make)
    from meeting_scribe import radio_claim

    monkeypatch.setattr(radio_claim, "splat_owns_radio", lambda: True)
    captive, _admin = http_server.build_listeners()
    assert captive == [], "captive :80 must be ceded to splatfarm"
    assert all(p != 80 for _h, p in seen), (
        "must NOT attempt to bind :80 when splatfarm owns the radio"
    )


def test_assert_tls_certs_present_passes_when_files_exist(monkeypatch, tmp_path) -> None:
    """When ``certs/cert.pem`` + ``key.pem`` exist, assert is a no-op.

    The helper only checks file existence (not content validity) so
    bogus placeholder bytes are sufficient. We avoid the PEM
    ``-----BEGIN ...`` strings so the repo secret-scanner doesn't
    flag the test fixture as a leaked key.
    """
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_bytes(b"not-a-real-cert\n")
    key.write_bytes(b"not-a-real-key\n")
    monkeypatch.setattr(http_server, "_TLS_CERT", cert)
    monkeypatch.setattr(http_server, "_TLS_KEY", key)
    http_server.assert_tls_certs_present()  # must not raise


def test_assert_tls_certs_present_fails_with_clear_message(monkeypatch, tmp_path) -> None:
    """Missing certs → RuntimeError with the remediation command."""
    monkeypatch.setattr(http_server, "_TLS_CERT", tmp_path / "missing.pem")
    monkeypatch.setattr(http_server, "_TLS_KEY", tmp_path / "missing.key")
    with pytest.raises(RuntimeError, match="meeting-scribe setup"):
        http_server.assert_tls_certs_present()


def test_default_https_port_is_4443() -> None:
    """Hard guard against accidentally reverting to :8443 (occupied by
    autosre.dropbox.proxy on this appliance)."""
    assert http_server._HTTPS_PORT == 4443
    assert http_server._HTTP_PORT == 80
    assert http_server._AP_IP == "10.42.0.1"


# ─── serve_listeners shutdown wiring ───────────────────────────
#
# The daemon's SIGTERM handler sets an asyncio.Event; serve_listeners must
# consume it and flip should_exit on every uvicorn server. Before that
# wiring existed nothing ever told uvicorn to exit, so `systemctl stop`
# hung the full TimeoutStopSec=10 and got SIGKILLed.


class _FakeServer:
    """Stands in for _NoSignalServer: serve() runs until should_exit."""

    instances: ClassVar[list] = []

    def __init__(self, config) -> None:
        self.config = config
        self.started = False
        self.should_exit = False
        _FakeServer.instances.append(self)

    async def serve(self, sockets=None) -> None:
        self.started = True
        while not self.should_exit:
            await asyncio.sleep(0.01)


def test_stop_event_drains_listeners(monkeypatch) -> None:
    """stop.set() flips should_exit on the active servers and
    serve_listeners returns (graceful drain, no SIGKILL)."""
    _FakeServer.instances.clear()
    monkeypatch.setattr(http_server, "_NoSignalServer", _FakeServer)
    import meeting_scribe.hotspot.captive_http_app as cap

    monkeypatch.setattr(cap, "build_captive_http_app", lambda: object())

    ready = {"fired": False}

    async def _drive() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(
            http_server.serve_listeners(
                [object()],
                [],
                on_ready=lambda: ready.__setitem__("fired", True),
                stop=stop,
            )
        )
        for _ in range(200):
            if ready["fired"]:
                break
            await asyncio.sleep(0.01)
        assert ready["fired"], "on_ready never fired - server never started"
        stop.set()
        await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(_drive())
    assert _FakeServer.instances, "captive server was never constructed"
    assert all(s.should_exit for s in _FakeServer.instances)


def test_all_listeners_disabled_without_stop_returns() -> None:
    """Every listener disabled + no stop event: return, don't crash on an
    empty asyncio.wait set."""
    asyncio.run(http_server.serve_listeners([], []))
