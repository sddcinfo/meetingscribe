"""Single-owner reconcile for the glasses/speakerphone WirePlumber fragments.

The single-owner design (see ``cli/host_setup._install_glasses_bt_ownership``)
re-enables the bluez + alsa monitors for the OPERATOR ALONE via per-user
``61-ms-*-owner-on.lua`` fragments. A copy that leaks into a NON-operator home
(the personal-login-pollution root cause) makes that user's WirePlumber a competing
A2DP / ALSA owner and, if the user lingers, it can win the race for the seatless
operator's glasses and starve TTS.

This module owns the codified repair, split out of ``host_setup`` to keep that
file under the house line ceiling:

* a shared read-only enumerator of the NON-operator login accounts,
* the read-only stray enumerator the ``doctor`` gate uses for detection,
* the ONE safe-deletion implementation (fork + privilege drop + ``O_NOFOLLOW``
  fd descent + ``unlink(dir_fd=...)``), TOCTOU-safe and privilege-correct,
* the running-owner eviction (restart the offending user's WirePlumber so the
  monitor releases its held transport) plus an operator-side A2DP re-nudge.

Best-effort throughout: one account's failure never aborts the others, and a
missing operator account (dev box) is caught by the caller. Imported lazily by
``host_setup`` (the privileged caller) and ``doctor`` (read-only), so nothing
here is on ``host_setup``'s import path and there is no import cycle.
"""

from __future__ import annotations

import os
import pwd
import subprocess
from pathlib import Path

from meeting_scribe.cli.host_setup import OperatorIdentity, _ok, _warn

# gdm greeter home: the third WirePlumber instance that can exist on the box
# besides the operator and any dev login. Its owner-on fragment would race the
# operator identically, so it is swept alongside the /home accounts.
_GDM_HOME = Path("/var/lib/gdm3")

# The two operator owner-on fragments, each as (path components under $HOME,
# filename). A stray copy in a NON-operator home makes that user a competing
# bluez/alsa owner; removing it also removes its ``.disabled-by-agent`` leftover
# (a prior emergency-recovery rename), which is inert but should not accrete.
_OWNER_ON_FRAGMENTS: tuple[tuple[tuple[str, ...], str], ...] = (
    ((".config", "wireplumber", "bluetooth.lua.d"), "61-ms-bt-owner-on.lua"),
    ((".config", "wireplumber", "main.lua.d"), "61-ms-alsa-owner-on.lua"),
)
_DISABLED_SUFFIX = ".disabled-by-agent"


def _iter_non_operator_owner_users(
    operator_identity: OperatorIdentity,
) -> list[tuple[str, int, int, Path]]:
    """``(name, uid, gid, home)`` for each NON-operator login account whose home
    is under ``/home`` or is the gdm home, deduped by uid.

    Skips the operator itself and any passwd entry sharing the operator's uid or
    resolved home, so an operator alias is never swept as a stray. Shared by the
    read-only stray enumerator (doctor) and the privileged reconcile (removal)
    so both act on exactly the same account set.
    """
    out: list[tuple[str, int, int, Path]] = []
    seen: set[int] = set()
    for entry in pwd.getpwall():
        home = Path(entry.pw_dir)
        if not (str(home).startswith("/home/") or home == _GDM_HOME):
            continue
        if entry.pw_name == operator_identity.name or entry.pw_uid == operator_identity.uid:
            continue
        if home == operator_identity.home:
            continue
        if entry.pw_uid in seen:
            continue
        seen.add(entry.pw_uid)
        out.append((entry.pw_name, entry.pw_uid, entry.pw_gid, home))
    return out


def enumerate_non_operator_owner_strays(
    operator_identity: OperatorIdentity,
) -> tuple[list[Path], list[Path]]:
    """Read-only: existing, non-``*.disabled*`` owner-on fragments in every
    NON-operator home, split into ``(bt_strays, alsa_strays)``.

    An active owner-on fragment in a non-operator home is a competing A2DP /
    ALSA owner, the fault the doctor gate must surface. ``*.disabled*``
    leftovers are deliberately NOT returned: they are inert and only
    informational. Shares ``_iter_non_operator_owner_users`` with the
    privileged reconcile so detection and remediation cover the same accounts.
    """
    bt: list[Path] = []
    alsa: list[Path] = []
    for _name, _uid, _gid, home in _iter_non_operator_owner_users(operator_identity):
        wp = home / ".config" / "wireplumber"
        bt_path = wp / "bluetooth.lua.d" / "61-ms-bt-owner-on.lua"
        alsa_path = wp / "main.lua.d" / "61-ms-alsa-owner-on.lua"
        if bt_path.exists():
            bt.append(bt_path)
        if alsa_path.exists():
            alsa.append(alsa_path)
    return bt, alsa


def _drop_to_user(name: str, uid: int, gid: int) -> None:
    """Drop the current (root) process to the target user.

    Order is load-bearing: ``initgroups`` (which needs root) installs the
    user's supplementary groups and clears root's; ``setgid`` must precede
    ``setuid`` because once the real uid is dropped the process can no longer
    change its groups. Isolated as a module function so a test can monkeypatch
    it to a no-op and exercise the fd descent + unlink in-process.
    """
    os.initgroups(name, gid)
    os.setgid(gid)
    os.setuid(uid)


def _unlink_fragment_dirfd(home: Path, rel_dir_components: tuple[str, ...], filename: str) -> None:
    """Open ``home`` then each path component with ``O_NOFOLLOW`` directory fds
    and ``unlink`` ``filename`` relative to the leaf fd.

    Operating purely on fds (never re-resolving a pathname) is TOCTOU-safe, and
    ``O_NOFOLLOW`` makes a symlinked component raise ``OSError`` (ELOOP) so a
    planted symlink cannot redirect the unlink outside the intended home. A
    missing component or target raises ``FileNotFoundError`` (nothing to
    remove). Directly callable on a tmp tree for unit tests.
    """
    dfd = os.open(str(home), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for comp in rel_dir_components:
            nfd = os.open(comp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
            os.close(dfd)
            dfd = nfd
        os.unlink(filename, dir_fd=dfd)
    finally:
        os.close(dfd)


def _unlink_fragment_as_user(
    uid: int, gid: int, name: str, home: Path, rel_dir_components: tuple[str, ...], filename: str
) -> bool:
    """Remove one fragment from a NON-operator home *as that user*, safely.

    Forks; the child drops to the target user (:func:`_drop_to_user`) then runs
    the ``O_NOFOLLOW`` fd descent + unlink (:func:`_unlink_fragment_dirfd`),
    mapping the outcome to an exit code the parent interprets: 0 removed, 2
    absent (fine), anything else failed. Returns True only when a file was
    actually removed. Best-effort: a failure is logged, never raised.
    """
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            _drop_to_user(name, uid, gid)
            _unlink_fragment_dirfd(home, rel_dir_components, filename)
            code = 0
        except FileNotFoundError:
            code = 2
        except BaseException:
            code = 1
        finally:
            os._exit(code)
    _pid, status = os.waitpid(pid, 0)
    exit_code = os.waitstatus_to_exitcode(status)
    if exit_code == 0:
        return True
    if exit_code == 2:
        return False
    _warn(f"could not remove {filename} from {name}'s home (worker exit {exit_code})")
    return False


def _run_as_user(
    name: str, uid: int, argv: list[str], *, timeout: int = 30
) -> subprocess.CompletedProcess[str]:
    """Run ``argv`` as ``name`` with a synthesized user bus so
    ``systemctl --user`` / ``pw-dump`` reach that user's manager. Root uses
    ``sudo -n -u`` (the operator has NOPASSWD; a non-root caller simply gets a
    non-zero result, which every caller treats as 'not running / not owned')."""
    prefix = [
        "sudo",
        "-n",
        "-u",
        name,
        "env",
        f"XDG_RUNTIME_DIR=/run/user/{uid}",
        f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus",
    ]
    return subprocess.run(  # noqa: S603
        prefix + argv, capture_output=True, text=True, timeout=timeout, check=False
    )


def _user_wireplumber_running(name: str, uid: int) -> bool:
    """True when the user's ``systemctl --user`` reports wireplumber active."""
    try:
        r = _run_as_user(name, uid, ["systemctl", "--user", "is-active", "wireplumber"], timeout=10)
    except OSError, subprocess.SubprocessError:
        return False
    return r.returncode == 0 and r.stdout.strip() == "active"


def _evict_running_wireplumber(name: str, uid: int) -> None:
    """Restart a non-operator user's WirePlumber so its just-removed owner-on
    fragment stops applying.

    Removing the file alone is not remediation: a running WirePlumber keeps the
    bluez/alsa monitor loaded and holds the A2DP transport until a restart
    reloads config. Only restarts a WirePlumber that is actually running, so a
    logged-out user is never started up. Best-effort.
    """
    if not _user_wireplumber_running(name, uid):
        return
    try:
        r = _run_as_user(name, uid, ["systemctl", "--user", "restart", "wireplumber"], timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        _warn(f"could not restart {name}'s wireplumber to release the competing owner: {exc}")
        return
    if r.returncode == 0:
        _ok(f"restarted {name}'s wireplumber (released the competing bluez/alsa owner)")
    else:
        _warn(f"could not restart {name}'s wireplumber: {r.stderr.strip()[:160]}")


def _nudge_operator_a2dp() -> None:
    """After evicting a competing owner, re-drive operator-side A2DP once so the
    freed transport reattaches to the operator promptly.

    Best-effort: the always-on connector loop (``glasses_audio_reconcile``)
    reclaims the transport regardless, so a failure here only costs one tick.
    """
    try:
        import asyncio

        from meeting_scribe.audio.glasses_audio_reconcile import _bt_connect_profile
        from meeting_scribe.glasses_display import _resolve_glasses_mac

        mac = _resolve_glasses_mac()
        if not mac:
            _ok("competing owner evicted; the A2DP connector loop reclaims the transport")
            return
        asyncio.run(_bt_connect_profile(mac))
        _ok(f"re-nudged operator-side A2DP for {mac}")
    except Exception as exc:
        _warn(f"operator A2DP re-nudge skipped ({exc}); the connector loop reclaims the transport")


def reconcile_non_operator_owner_fragments(operator_identity: OperatorIdentity) -> None:
    """Evict competing single-owner 'on' fragments from every NON-operator home.

    Root-only (called from ``host_setup._install_glasses_bt_ownership``). For
    each non-operator account it removes ONLY the two exact owner-on fragments
    and their ``.disabled-by-agent`` leftovers via the TOCTOU-safe
    :func:`_unlink_fragment_as_user`, then, when a *live* fragment was actually
    removed, restarts that user's WirePlumber so the running monitor releases
    the held A2DP transport, and finally re-nudges operator-side A2DP once.
    Best-effort throughout: one account's failure never aborts the others.
    """
    evicted = False
    for name, uid, gid, home in _iter_non_operator_owner_users(operator_identity):
        removed_live = False
        for rel_dir, filename in _OWNER_ON_FRAGMENTS:
            if _unlink_fragment_as_user(uid, gid, name, home, rel_dir, filename):
                removed_live = True
                _ok(f"removed stray {'/'.join(rel_dir)}/{filename} from {name}'s home")
            if _unlink_fragment_as_user(uid, gid, name, home, rel_dir, filename + _DISABLED_SUFFIX):
                _ok(f"removed inert {'/'.join(rel_dir)}/{filename}{_DISABLED_SUFFIX} from {name}")
        if removed_live:
            evicted = True
            _evict_running_wireplumber(name, uid)
    if evicted:
        _nudge_operator_a2dp()
