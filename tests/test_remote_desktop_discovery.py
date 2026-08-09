"""Seat0 X display + cookie discovery for physical remote desktop.

Physical mode captures the real seat0 console, so the root auth helper must
resolve the active display + Xorg cookie correctly across the GDM greeter, a
logged-in user session, and the ambiguous moment in between. These tests drive
:func:`discovery.resolve_active_x` and its parsers with fake
loginctl/proc/socket inputs so the timing-dependent logic is covered off-box.
"""

from __future__ import annotations

import pytest

import meeting_scribe.remote_desktop.discovery as discovery


def _greeter_props() -> dict[str, str]:
    # The greeter's logind Display property is empty (verified live), so the
    # display must come from the socket, not the property.
    return {
        "Active": "yes",
        "Type": "x11",
        "Leader": "3150",
        "Display": "",
        "User": "126",
        "VTNr": "1",
    }


def _user_props() -> dict[str, str]:
    return {
        "Active": "yes",
        "Type": "x11",
        "Leader": "4200",
        "Display": ":1",
        "User": "1002",
        "VTNr": "2",
    }


def test_resolve_greeter_uses_socket_and_gdm_cookie(monkeypatch) -> None:
    monkeypatch.setattr(discovery, "_active_session", lambda: "c1")
    monkeypatch.setattr(discovery, "_session_props", lambda s: _greeter_props())
    monkeypatch.setattr(
        discovery, "_select_xorg_auth", lambda uid, vt: "/run/user/126/gdm/Xauthority"
    )
    monkeypatch.setattr(discovery, "_display_from_sockets", lambda uid: ":0")

    display, auth = discovery.resolve_active_x()
    assert display == ":0"
    assert auth == "/run/user/126/gdm/Xauthority"


def test_resolve_user_session_prefers_logind_display(monkeypatch) -> None:
    monkeypatch.setattr(discovery, "_active_session", lambda: "c2")
    monkeypatch.setattr(discovery, "_session_props", lambda s: _user_props())
    monkeypatch.setattr(
        discovery, "_select_xorg_auth", lambda uid, vt: "/run/user/1002/gdm/Xauthority"
    )
    # Socket resolver must NOT be consulted when the property is populated.
    monkeypatch.setattr(
        discovery,
        "_display_from_sockets",
        lambda uid: pytest.fail("socket fallback used despite a populated Display prop"),
    )

    display, auth = discovery.resolve_active_x()
    assert display == ":1"
    assert auth == "/run/user/1002/gdm/Xauthority"


def test_resolve_wayland_is_unsupported(monkeypatch) -> None:
    props = _user_props() | {"Type": "wayland"}
    monkeypatch.setattr(discovery, "_active_session", lambda: "c3")
    monkeypatch.setattr(discovery, "_session_props", lambda s: props)
    with pytest.raises(discovery.Unsupported):
        discovery.resolve_active_x()


def test_resolve_no_session_is_not_ready(monkeypatch) -> None:
    monkeypatch.setattr(discovery, "_active_session", lambda: None)
    with pytest.raises(discovery.NotReady):
        discovery.resolve_active_x()


def test_resolve_environ_fallback_when_socket_and_xorg_ambiguous(monkeypatch) -> None:
    monkeypatch.setattr(discovery, "_active_session", lambda: "c4")
    monkeypatch.setattr(discovery, "_session_props", lambda s: _greeter_props())
    monkeypatch.setattr(discovery, "_select_xorg_auth", lambda uid, vt: None)
    monkeypatch.setattr(discovery, "_display_from_sockets", lambda uid: None)
    monkeypatch.setattr(
        discovery,
        "_display_from_environ",
        lambda leader: (":0", "/run/user/126/gdm/Xauthority"),
    )

    display, auth = discovery.resolve_active_x()
    assert display == ":0"
    assert auth == "/run/user/126/gdm/Xauthority"


def test_resolve_raises_not_ready_when_unresolvable(monkeypatch) -> None:
    monkeypatch.setattr(discovery, "_active_session", lambda: "c5")
    monkeypatch.setattr(discovery, "_session_props", lambda s: _greeter_props())
    monkeypatch.setattr(discovery, "_select_xorg_auth", lambda uid, vt: None)
    monkeypatch.setattr(discovery, "_display_from_sockets", lambda uid: None)
    monkeypatch.setattr(discovery, "_display_from_environ", lambda leader: (None, None))
    with pytest.raises(discovery.NotReady):
        discovery.resolve_active_x()


def test_session_props_parses_loginctl_output(monkeypatch) -> None:
    raw = "Active=yes\nType=x11\nLeader=3150\nDisplay=\nUser=126\nVTNr=1"
    monkeypatch.setattr(discovery, "_run", lambda argv, timeout=5.0: raw)
    props = discovery._session_props("c1")
    assert props["Active"] == "yes"
    assert props["Type"] == "x11"
    assert props["Display"] == ""
    assert props["User"] == "126"


def test_select_xorg_auth_single(monkeypatch) -> None:
    monkeypatch.setattr(
        discovery, "_xorg_processes", lambda: [(3351, "/run/user/126/gdm/Xauthority", "vt1")]
    )
    assert discovery._select_xorg_auth(126, "1") == "/run/user/126/gdm/Xauthority"


def test_select_xorg_auth_multiple_disambiguated_by_uid(monkeypatch) -> None:
    procs = [
        (3351, "/run/user/126/gdm/Xauthority", "vt1"),
        (4201, "/run/user/1002/gdm/Xauthority", "vt2"),
    ]
    monkeypatch.setattr(discovery, "_xorg_processes", lambda: procs)
    # The greeter (uid 126) and a starting user session (uid 1002) briefly
    # coexist; the owner uid of the -auth file breaks the tie.
    monkeypatch.setattr(
        discovery,
        "_file_uid",
        lambda p: 126 if "126" in p else 1002,
    )
    assert discovery._select_xorg_auth(1002, "2") == "/run/user/1002/gdm/Xauthority"


def test_display_from_sockets_single(monkeypatch) -> None:
    monkeypatch.setattr(discovery.os, "listdir", lambda path: ["X0"])
    monkeypatch.setattr(discovery, "_file_uid", lambda p: 126)
    assert discovery._display_from_sockets(126) == ":0"


def test_display_from_sockets_multiple_disambiguated_by_uid(monkeypatch) -> None:
    monkeypatch.setattr(discovery.os, "listdir", lambda path: ["X0", "X1"])
    monkeypatch.setattr(discovery, "_file_uid", lambda p: 126 if p.endswith("X0") else 1002)
    assert discovery._display_from_sockets(1002) == ":1"


def test_display_from_sockets_ambiguous_returns_none(monkeypatch) -> None:
    monkeypatch.setattr(discovery.os, "listdir", lambda path: ["X0", "X1"])
    monkeypatch.setattr(discovery, "_file_uid", lambda p: 999)
    assert discovery._display_from_sockets(1002) is None


def test_read_published_missing_returns_none(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(discovery, "DISPLAY_FILE", str(tmp_path / "display"))
    monkeypatch.setattr(discovery, "XAUTH_FILE", str(tmp_path / "Xauthority"))
    assert discovery.read_published() == (None, None)


def test_source_fingerprint_changes_with_cookie_bytes(monkeypatch, tmp_path) -> None:
    cookie = tmp_path / "Xauthority"
    cookie.write_bytes(b"cookie-one")
    first = discovery._source_fingerprint(":0", str(cookie))
    # A greeter restart reuses the same auth path with fresh cookie bytes; the
    # fingerprint must change so the helper republishes and the viewer follows.
    cookie.write_bytes(b"cookie-two")
    second = discovery._source_fingerprint(":0", str(cookie))
    assert first != second
