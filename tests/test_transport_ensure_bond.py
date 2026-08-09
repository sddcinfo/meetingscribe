"""ensure_bond tolerates a connect that exits nonzero but still links up.

`bluetoothctl connect` connects every profile a device advertises and exits
nonzero if a subconnection fails. The GO3 advertises an A2DP sink UUID but routes
no sink, so `connect` returns `br-connection-unknown` even though it brought the
ACL link up. ch5 needs only the link, so ensure_bond must treat a post-connect
`Connected: yes` as success (else the display sidecar crash-loops). A device that
stays offline still fails loudly.
"""

import pytest

from inmo_go3.core import transport
from inmo_go3.core.transport import TransportError

MAC = "0C:86:29:CB:0C:B0"


@pytest.fixture(autouse=True)
def _instant_settle(monkeypatch):
    monkeypatch.setattr(transport.time, "sleep", lambda *_: None)
    monkeypatch.setattr(transport, "is_paired", lambda mac: True)
    monkeypatch.setattr(transport, "trust", lambda mac: "trusted")


def test_tolerates_nonzero_connect_when_link_came_up(monkeypatch):
    linked = {"up": False}

    def fake_connect(mac):
        linked["up"] = True  # the ACL link is up before bluetoothctl reports the failure
        raise TransportError("bluetoothctl connect failed (exit 1): br-connection-unknown")

    monkeypatch.setattr(transport, "connect_device", fake_connect)
    monkeypatch.setattr(transport, "is_connected", lambda mac: linked["up"])

    transport.ensure_bond(MAC)  # must not raise


def test_still_raises_when_device_stays_offline(monkeypatch):
    monkeypatch.setattr(transport, "is_connected", lambda mac: False)

    def fake_connect(mac):
        raise TransportError("genuinely unreachable")

    monkeypatch.setattr(transport, "connect_device", fake_connect)

    with pytest.raises(TransportError):
        transport.ensure_bond(MAC)


def test_skips_connect_entirely_when_already_connected(monkeypatch):
    calls = {"connect": 0}

    def fake_connect(mac):
        calls["connect"] += 1
        return "connected"

    monkeypatch.setattr(transport, "connect_device", fake_connect)
    monkeypatch.setattr(transport, "is_connected", lambda mac: True)

    transport.ensure_bond(MAC)
    assert calls["connect"] == 0
