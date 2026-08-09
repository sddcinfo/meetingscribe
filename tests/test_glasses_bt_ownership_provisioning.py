"""Tests for the glasses/speakerphone BT-audio single-ownership fragments and
the host_setup / install_service install steps that copy them.

Covers both halves of the mechanism (see
``cli/host_setup._install_glasses_bt_ownership`` for the full write-up):

* System "off" fragments (``provisioning/wireplumber/{bluetooth,main}.lua.d/
  60-ms-*-owner-off.lua``) disable the bluez + alsa monitors for every user
  by default - installed to ``/etc`` at provision time.
* Operator "on" fragments (``61-ms-*-owner-on.lua``) re-enable each monitor
  for the operator alone, with the bluez one also dropping HFP roles - copied
  into the operator's own ``~/.config`` at install-service time.

All privileged / systemctl calls are mocked; nothing here touches real
system paths or a real WirePlumber process.
"""

from __future__ import annotations

import getpass
import os
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from meeting_scribe.cli import glasses_owner as go_mod
from meeting_scribe.cli import host_setup as host_setup_mod

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PROVISIONING_WP = _REPO_ROOT / "provisioning" / "wireplumber"

_SYSTEM_BT_OFF = _PROVISIONING_WP / "bluetooth.lua.d" / "60-ms-bt-owner-off.lua"
_SYSTEM_ALSA_OFF = _PROVISIONING_WP / "main.lua.d" / "60-ms-alsa-owner-off.lua"
_OPERATOR_BT_ON = _PROVISIONING_WP / "bluetooth.lua.d" / "61-ms-bt-owner-on.lua"
_OPERATOR_ALSA_ON = _PROVISIONING_WP / "main.lua.d" / "61-ms-alsa-owner-on.lua"


def _fake_pw(name: str, uid: int, gid: int, home: Path | str) -> types.SimpleNamespace:
    """A minimal ``pwd.struct_passwd`` stand-in (only the fields the code reads)."""
    return types.SimpleNamespace(pw_name=name, pw_uid=uid, pw_gid=gid, pw_dir=str(home))


def _make_owner_home(base: Path, name: str) -> tuple[Path, Path, Path]:
    """Create ``<base>/<name>`` with both active owner-on fragments; return
    ``(home, bt_fragment, alsa_fragment)``."""
    home = base / name
    bt_dir = home / ".config" / "wireplumber" / "bluetooth.lua.d"
    alsa_dir = home / ".config" / "wireplumber" / "main.lua.d"
    bt_dir.mkdir(parents=True)
    alsa_dir.mkdir(parents=True)
    bt = bt_dir / "61-ms-bt-owner-on.lua"
    bt.write_text("bluez_monitor.enabled = true\n", encoding="utf-8")
    alsa = alsa_dir / "61-ms-alsa-owner-on.lua"
    alsa.write_text("alsa_monitor.enabled = true\n", encoding="utf-8")
    return home, bt, alsa


# ── the four fragments exist with the expected enable flags ──────────────


def test_system_bt_off_fragment_disables_bluez_monitor():
    body = _SYSTEM_BT_OFF.read_text(encoding="utf-8")
    assert "bluez_monitor.enabled = false" in body


def test_system_alsa_off_fragment_disables_alsa_monitor():
    body = _SYSTEM_ALSA_OFF.read_text(encoding="utf-8")
    assert "alsa_monitor.enabled = false" in body


def test_operator_bt_on_fragment_enables_monitor_and_drops_hfp():
    body = _OPERATOR_BT_ON.read_text(encoding="utf-8")
    assert "bluez_monitor.enabled = true" in body
    assert 'bluez_monitor.properties["with-logind"] = false' in body
    # The load-bearing HFP fix: the roles list is a2dp_source-only. Assert
    # both the exact value AND that no line actually assigns an hfp role
    # (the surrounding comment explaining WHY legitimately says "hfp").
    assert '["bluez5.roles"] = "[ a2dp_source ]"' in body
    role_lines = [line for line in body.splitlines() if "bluez5.roles" in line and "=" in line]
    assert role_lines == ['bluez_monitor.properties["bluez5.roles"] = "[ a2dp_source ]"']


def test_operator_alsa_on_fragment_enables_monitor():
    body = _OPERATOR_ALSA_ON.read_text(encoding="utf-8")
    assert "alsa_monitor.enabled = true" in body


def test_fragment_numbering_sits_between_stock_enable_and_90_enable_all():
    """60 < 61 < 90 is the load-bearing ordering documented in every
    fragment - assert the literal filenames encode it, so a rename can't
    silently break the contract."""
    for path in (_SYSTEM_BT_OFF, _SYSTEM_ALSA_OFF):
        assert path.name.startswith("60-")
    for path in (_OPERATOR_BT_ON, _OPERATOR_ALSA_ON):
        assert path.name.startswith("61-")


# ── host_setup._install_glasses_bt_ownership (system "off" halves) ───────


def test_install_glasses_bt_ownership_installs_both_off_fragments(tmp_path):
    installed: list[list[str]] = []

    def fake_priv(argv, **_kw):
        installed.append(argv)
        return MagicMock(returncode=0)

    with (
        patch.object(host_setup_mod, "_priv", side_effect=fake_priv),
        patch.object(go_mod, "reconcile_non_operator_owner_fragments"),
        patch(
            "subprocess.run",
            return_value=MagicMock(returncode=0),
        ),
    ):
        host_setup_mod._install_glasses_bt_ownership(_REPO_ROOT, "delladmin")

    installs = [argv for argv in installed if argv[0] == "install"]
    dests = {argv[-1] for argv in installs}
    assert "/etc/wireplumber/bluetooth.lua.d/60-ms-bt-owner-off.lua" in dests
    assert "/etc/wireplumber/main.lua.d/60-ms-alsa-owner-off.lua" in dests
    for argv in installs:
        assert str(_PROVISIONING_WP) in argv[-2]  # copies FROM the repo source


def test_install_glasses_bt_ownership_missing_source_warns_not_raises(tmp_path):
    """A repo with no provisioning/wireplumber tree (e.g. a bare tmp_path in a
    test) must not raise - each fragment install is independently best-effort."""
    with (
        patch.object(host_setup_mod, "_priv", return_value=MagicMock(returncode=0)),
        patch.object(go_mod, "reconcile_non_operator_owner_fragments"),
        patch("subprocess.run", return_value=MagicMock(returncode=0)),
    ):
        host_setup_mod._install_glasses_bt_ownership(tmp_path / "nonexistent-repo", "delladmin")


# ── host_setup.install_glasses_audio_owner_fragments (operator "on" halves) ─


def _operator_identity_at(home: Path) -> host_setup_mod.OperatorIdentity:
    """An identity whose NAME is the current user, so the writer's non-operator
    guard passes, but whose HOME is a tmp dir (destination is passwd-based now,
    not XDG_CONFIG_HOME)."""
    return host_setup_mod.OperatorIdentity(
        name=getpass.getuser(), uid=os.getuid(), gid=os.getgid(), home=home
    )


def test_install_glasses_audio_owner_fragments_writes_both_and_restarts(tmp_path):
    restarted: list[list[str]] = []
    with (
        patch.object(
            host_setup_mod, "_resolve_operator", return_value=_operator_identity_at(tmp_path)
        ),
        patch(
            "subprocess.run",
            side_effect=lambda argv, **kw: restarted.append(argv) or MagicMock(returncode=0),
        ),
    ):
        ok = host_setup_mod.install_glasses_audio_owner_fragments(repo=_REPO_ROOT, quiet=True)

    assert ok is True
    wp = tmp_path / ".config" / "wireplumber"
    bt_dst = wp / "bluetooth.lua.d" / "61-ms-bt-owner-on.lua"
    alsa_dst = wp / "main.lua.d" / "61-ms-alsa-owner-on.lua"
    assert bt_dst.read_text(encoding="utf-8") == _OPERATOR_BT_ON.read_text(encoding="utf-8")
    assert alsa_dst.read_text(encoding="utf-8") == _OPERATOR_ALSA_ON.read_text(encoding="utf-8")
    assert ["systemctl", "--user", "restart", "wireplumber"] in restarted


def test_install_glasses_audio_owner_fragments_idempotent_no_restart_on_second_run(tmp_path):
    with patch.object(
        host_setup_mod, "_resolve_operator", return_value=_operator_identity_at(tmp_path)
    ):
        with patch("subprocess.run", return_value=MagicMock(returncode=0)):
            host_setup_mod.install_glasses_audio_owner_fragments(repo=_REPO_ROOT, quiet=True)

        restarted: list[list[str]] = []
        with patch(
            "subprocess.run",
            side_effect=lambda argv, **kw: restarted.append(argv) or MagicMock(returncode=0),
        ):
            ok = host_setup_mod.install_glasses_audio_owner_fragments(repo=_REPO_ROOT, quiet=True)

    assert ok is True
    assert restarted == []  # unchanged bytes -> no restart


def test_install_glasses_audio_owner_fragments_missing_source_returns_false(tmp_path):
    with (
        patch.object(
            host_setup_mod, "_resolve_operator", return_value=_operator_identity_at(tmp_path)
        ),
        patch("subprocess.run", return_value=MagicMock(returncode=0)),
    ):
        ok = host_setup_mod.install_glasses_audio_owner_fragments(
            repo=tmp_path / "nonexistent-repo", quiet=True
        )
    assert ok is False


def test_install_glasses_audio_owner_fragments_skips_non_operator_caller(tmp_path, monkeypatch):
    """The pollution scenario: run directly as a NON-operator (fielduser) with the
    operator defaulted. The destination is the operator's home, not the caller's,
    and the guard refuses to write since we are neither the operator nor in its
    user bus. Nothing is written and the function returns False."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/0")  # not /run/user/<op uid>
    operator = host_setup_mod.OperatorIdentity(
        name="delladmin", uid=424242, gid=424242, home=tmp_path
    )
    with (
        patch.object(host_setup_mod, "_resolve_operator", return_value=operator),
        patch("meeting_scribe.cli.host_setup.getpass.getuser", return_value="fielduser"),
        patch("subprocess.run", side_effect=AssertionError("must not restart wireplumber")),
    ):
        ok = host_setup_mod.install_glasses_audio_owner_fragments(quiet=True)

    assert ok is False
    assert not (tmp_path / ".config").exists()


def test_install_glasses_audio_owner_fragments_writes_when_in_operator_user_bus(
    tmp_path, monkeypatch
):
    """Even when the euid name differs, a process re-execed into the operator's
    user bus (XDG_RUNTIME_DIR = /run/user/<operator uid>) is trusted to write."""
    operator = host_setup_mod.OperatorIdentity(
        name="delladmin", uid=525252, gid=525252, home=tmp_path
    )
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/525252")
    with (
        patch.object(host_setup_mod, "_resolve_operator", return_value=operator),
        patch("meeting_scribe.cli.host_setup.getpass.getuser", return_value="root"),
        patch("subprocess.run", return_value=MagicMock(returncode=0)),
    ):
        ok = host_setup_mod.install_glasses_audio_owner_fragments(repo=_REPO_ROOT, quiet=True)

    assert ok is True
    assert (
        tmp_path / ".config" / "wireplumber" / "bluetooth.lua.d" / "61-ms-bt-owner-on.lua"
    ).exists()


# ── _resolve_operator (canonical default, never the caller) ──────────────


def test_resolve_operator_defaults_to_canonical_not_caller(monkeypatch):
    monkeypatch.delenv("MEETING_SCRIBE_OPERATOR", raising=False)
    seen: dict[str, str] = {}

    def _getpwnam(name):
        seen["name"] = name
        return _fake_pw(name, 1001, 1001, "/home/delladmin")

    with (
        patch("meeting_scribe.cli.host_setup.getpass.getuser", return_value="fielduser"),
        patch("meeting_scribe.cli.host_setup.pwd.getpwnam", side_effect=_getpwnam),
    ):
        identity = host_setup_mod._resolve_operator(None)

    assert seen["name"] == "delladmin"  # canonical, NOT the caller fielduser
    assert identity == host_setup_mod.OperatorIdentity(
        "delladmin", 1001, 1001, Path("/home/delladmin")
    )


def test_resolve_operator_honours_explicit_override(monkeypatch):
    monkeypatch.delenv("MEETING_SCRIBE_OPERATOR", raising=False)
    with patch(
        "meeting_scribe.cli.host_setup.pwd.getpwnam",
        side_effect=lambda n: _fake_pw(n, 7, 7, f"/home/{n}"),
    ):
        identity = host_setup_mod._resolve_operator("someop")
    assert identity.name == "someop"
    assert identity.home == Path("/home/someop")


# ── _iter_non_operator_owner_users (shared enumeration + filtering) ───────


def test_iter_non_operator_owner_users_filters_and_dedups():
    operator = host_setup_mod.OperatorIdentity("delladmin", 1001, 1001, Path("/home/delladmin"))
    entries = [
        _fake_pw("root", 0, 0, "/root"),  # not /home or gdm -> excluded
        _fake_pw("delladmin", 1001, 1001, "/home/delladmin"),  # operator -> excluded
        _fake_pw("fielduser", 1000, 1000, "/home/fielduser"),  # included
        _fake_pw("gdm", 125, 125, "/var/lib/gdm3"),  # gdm greeter -> included
        _fake_pw("alias_uid", 1001, 9, "/home/aliasu"),  # shares operator uid -> excluded
        _fake_pw("alias_home", 3003, 9, "/home/delladmin"),  # shares operator home -> excluded
        _fake_pw("fielduser_dup", 1000, 1000, "/home/other"),  # dup uid -> deduped out
        _fake_pw("daemon", 2, 2, "/usr/sbin"),  # system path -> excluded
    ]
    with patch("meeting_scribe.cli.host_setup.pwd.getpwall", return_value=entries):
        got = go_mod._iter_non_operator_owner_users(operator)

    assert [t[0] for t in got] == ["fielduser", "gdm"]


# ── enumerate_non_operator_owner_strays (read-only, doctor) ──────────────


def test_enumerate_strays_excludes_disabled_and_missing(tmp_path):
    home, btf, alsaf = _make_owner_home(tmp_path, "fielduser")
    # A disabled backup at the exact stray name must NOT be enumerated (inert).
    (
        home
        / ".config"
        / "wireplumber"
        / "bluetooth.lua.d"
        / "61-ms-bt-owner-on.lua.disabled-by-agent"
    ).write_text("inert", encoding="utf-8")
    empty = tmp_path / "empty"
    empty.mkdir()
    users = [("fielduser", 1000, 1000, home), ("empty", 1004, 1004, empty)]
    operator = host_setup_mod.OperatorIdentity("delladmin", 1001, 1001, tmp_path / "delladmin")
    with patch.object(go_mod, "_iter_non_operator_owner_users", return_value=users):
        bt, alsa = go_mod.enumerate_non_operator_owner_strays(operator)

    assert bt == [btf]
    assert alsa == [alsaf]


# ── the single safe-deletion implementation ──────────────────────────────


def test_unlink_fragment_dirfd_removes_target(tmp_path):
    home, btf, _alsa = _make_owner_home(tmp_path, "fielduser")
    go_mod._unlink_fragment_dirfd(
        home, (".config", "wireplumber", "bluetooth.lua.d"), "61-ms-bt-owner-on.lua"
    )
    assert not btf.exists()


def test_unlink_fragment_dirfd_absent_raises_filenotfound(tmp_path):
    with pytest.raises(FileNotFoundError):
        go_mod._unlink_fragment_dirfd(tmp_path, (".config",), "nope.lua")


def test_unlink_fragment_dirfd_refuses_symlinked_component(tmp_path):
    """A symlinked config-dir component must be refused (O_NOFOLLOW -> ELOOP),
    never followed, so a planted symlink cannot redirect the unlink. P0."""
    real = tmp_path / "real_dir"
    real.mkdir()
    victim = real / "61-ms-bt-owner-on.lua"
    victim.write_text("keep me", encoding="utf-8")
    cfg = tmp_path / ".config" / "wireplumber"
    cfg.mkdir(parents=True)
    (cfg / "bluetooth.lua.d").symlink_to(real, target_is_directory=True)

    with pytest.raises(OSError):
        go_mod._unlink_fragment_dirfd(
            tmp_path, (".config", "wireplumber", "bluetooth.lua.d"), "61-ms-bt-owner-on.lua"
        )
    assert victim.exists()  # the descent was refused, target untouched


# ── reconcile_non_operator_owner_fragments (fork + evict) ────────────────
#
# The privilege drop is monkeypatched to a no-op so the real fork + O_NOFOLLOW
# descent + unlink run in-process against tmp trees the test user owns; the
# eviction + nudge are mocked so no subprocess is spawned.


def test_reconcile_removes_strays_and_evicts(tmp_path, monkeypatch):
    monkeypatch.setattr(go_mod, "_drop_to_user", lambda *a: None)
    home, btf, alsaf = _make_owner_home(tmp_path, "fielduser")
    wp = home / ".config" / "wireplumber"
    bt_disabled = wp / "bluetooth.lua.d" / "61-ms-bt-owner-on.lua.disabled-by-agent"
    bt_disabled.write_text("inert", encoding="utf-8")
    unrelated = wp / "bluetooth.lua.d" / "89-unrelated.lua"
    unrelated.write_text("keep", encoding="utf-8")
    other_disabled = wp / "main.lua.d" / "51-sp325-pin.lua.disabled-by-agent"
    other_disabled.write_text("keep", encoding="utf-8")

    users = [("fielduser", os.getuid(), os.getgid(), home)]
    operator = host_setup_mod.OperatorIdentity("delladmin", 1001, 1001, tmp_path / "delladmin")
    with (
        patch.object(go_mod, "_iter_non_operator_owner_users", return_value=users),
        patch.object(go_mod, "_evict_running_wireplumber") as evict,
        patch.object(go_mod, "_nudge_operator_a2dp") as nudge,
    ):
        go_mod.reconcile_non_operator_owner_fragments(operator)

    assert not btf.exists()
    assert not alsaf.exists()
    assert not bt_disabled.exists()  # exact .disabled-by-agent sibling swept
    assert unrelated.exists()  # unrelated file untouched
    assert other_disabled.exists()  # unrelated *.disabled* untouched
    evict.assert_called_once_with("fielduser", os.getuid())
    nudge.assert_called_once()


def test_reconcile_no_eviction_when_nothing_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(go_mod, "_drop_to_user", lambda *a: None)
    empty = tmp_path / "fielduser"
    empty.mkdir()
    users = [("fielduser", os.getuid(), os.getgid(), empty)]
    operator = host_setup_mod.OperatorIdentity("delladmin", 1001, 1001, tmp_path / "delladmin")
    with (
        patch.object(go_mod, "_iter_non_operator_owner_users", return_value=users),
        patch.object(go_mod, "_evict_running_wireplumber") as evict,
        patch.object(go_mod, "_nudge_operator_a2dp") as nudge,
    ):
        go_mod.reconcile_non_operator_owner_fragments(operator)

    evict.assert_not_called()
    nudge.assert_not_called()


def test_reconcile_one_user_failure_does_not_abort_others(tmp_path, monkeypatch):
    home_bad, bad_bt, _bad_alsa = _make_owner_home(tmp_path, "baduser")
    home_ok, ok_bt, ok_alsa = _make_owner_home(tmp_path, "okuser")

    def _drop(name, uid, gid):
        if name == "baduser":
            raise PermissionError("simulated privilege-drop failure")

    monkeypatch.setattr(go_mod, "_drop_to_user", _drop)
    users = [
        ("baduser", os.getuid(), os.getgid(), home_bad),
        ("okuser", os.getuid(), os.getgid(), home_ok),
    ]
    operator = host_setup_mod.OperatorIdentity("delladmin", 1001, 1001, tmp_path / "delladmin")
    with (
        patch.object(go_mod, "_iter_non_operator_owner_users", return_value=users),
        patch.object(go_mod, "_evict_running_wireplumber"),
        patch.object(go_mod, "_nudge_operator_a2dp"),
    ):
        go_mod.reconcile_non_operator_owner_fragments(operator)

    assert bad_bt.exists()  # the failed user's fragment survived
    assert not ok_bt.exists()  # the other user was still cleaned
    assert not ok_alsa.exists()
