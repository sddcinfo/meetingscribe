"""Shared operator-context layer - every appliance command targets ``delladmin``.

The appliance runs as the dedicated ``delladmin`` operator: its repo clones,
venvs, ``systemctl --user`` units, kubeconfig, and state dirs all belong to that
account, never to whatever login user typed the command. Day-2 commands
(``start``/``stop``/``restart``, ``validate``, ``wifi``, ``install-service``,
``upgrade``) therefore must resolve the operator's checkout + user-manager - NOT
the caller's - so they work identically from a launcher clone or another sudo
login.

This module is the single resolver. Day-2 commands wrap their callback in
``@operator_command``: if the caller is already the operator we just synthesize
the user bus and run; otherwise, when a provisioned operator console exists, we
**re-exec** the same argv through ``sudo -u delladmin`` against the operator's
console. On a dev box (no ``~delladmin`` checkout) the re-exec is skipped and the
command runs in place, so this is a no-op until a box is actually provisioned.

Teardown / recovery commands (``clean-slate``, ``ensure-operator``, the
``bootstrap`` runner) are DELIBERATELY NOT wrapped - they must run as the caller
(root) and act on the operator by resolved path, never by first *becoming* the
operator (a command that re-execs as delladmin and then deletes delladmin would
kill its own process tree).
"""

from __future__ import annotations

import functools
import getpass
import os
import pwd
import sys
from collections.abc import Callable
from pathlib import Path

# Operator account name. Override for tests / non-standard installs.
_OPERATOR_ENV = "MEETING_SCRIBE_OPERATOR"
_DEFAULT_OPERATOR = "delladmin"
# Set to "1" to force every command to run in-place (no re-exec) - used on the
# dev box and inside the bootstrap runner, which is already the operator.
_NO_REEXEC_ENV = "MEETING_SCRIBE_NO_REEXEC"


def operator_user() -> str:
    return os.environ.get(_OPERATOR_ENV) or _DEFAULT_OPERATOR


def operator_home() -> Path | None:
    """The operator's home dir, or None if the account doesn't exist."""
    try:
        return Path(pwd.getpwnam(operator_user()).pw_dir)
    except KeyError:
        return None


def operator_uid() -> int | None:
    try:
        return pwd.getpwnam(operator_user()).pw_uid
    except KeyError:
        return None


def operator_repo(name: str = "meetingscribe") -> Path | None:
    """Path to the operator's deployed repo clone under ``paths.repo_root()``.

    The appliance convention puts code at ``/data/repos/<name>``
    (overridable via ``MEETING_SCRIBE_REPO_ROOT``), operator-owned, NOT in
    the operator's home: that is the checkout the live unit runs from. We
    resolve there - not ``~delladmin/<name>`` - so the day-2 re-exec targets
    the same code that is actually deployed, and so no stale home clone is
    needed to satisfy the lookup. Returns None only when the operator account
    is absent (nothing to re-exec into).
    """
    if operator_home() is None:
        return None
    from meeting_scribe.paths import repo_root

    return repo_root() / name


def operator_console() -> Path | None:
    """The operator's ``meeting-scribe`` console script, if its venv is built."""
    repo = operator_repo("meetingscribe")
    if repo is None:
        return None
    console = repo / ".venv" / "bin" / "meeting-scribe"
    return console if console.exists() else None


def is_operator() -> bool:
    return getpass.getuser() == operator_user()


def synthesize_user_bus() -> None:
    """Set XDG_RUNTIME_DIR + DBUS so ``systemctl --user`` works headlessly.

    A command invoked over ssh / from a provisioner has no login session, so
    these are unset and ``systemctl --user`` fails with "Failed to connect to
    bus". Point them at the current user's runtime dir (linger keeps it alive).
    """
    uid = os.getuid()
    runtime = os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    os.environ.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")


def ensure_running_as_operator() -> None:
    """Re-exec the current command as the operator, unless already there.

    No-op when: already the operator, re-exec disabled, or no provisioned
    operator console exists (dev box / pre-provision) - in those cases the
    command runs in place. Otherwise ``os.execvp`` hands off to the operator's
    console via ``sudo -u <operator>`` with the user bus wired, and never returns.
    """
    if is_operator():
        synthesize_user_bus()
        return
    if os.environ.get(_NO_REEXEC_ENV) == "1":
        synthesize_user_bus()
        return
    console = operator_console()
    uid = operator_uid()
    if console is None or uid is None:
        # Not a provisioned appliance (no operator checkout) - run in place.
        synthesize_user_bus()
        return
    op = operator_user()
    argv = [
        "sudo",
        "-u",
        op,
        "env",
        f"XDG_RUNTIME_DIR=/run/user/{uid}",
        f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus",
        f"{_NO_REEXEC_ENV}=1",
        str(console),
        *sys.argv[1:],
    ]
    os.execvp("sudo", argv)  # replaces this process; never returns  # noqa: S606, S607


def operator_command[F: Callable[..., object]](func: F) -> F:
    """Decorator: run a day-2 command in the operator's context.

    Apply to the click callback of appliance commands that touch the operator's
    checkout / units / state. NOT for teardown/recovery (clean-slate,
    ensure-operator, bootstrap) - see the module docstring.
    """

    @functools.wraps(func)
    def wrapper(*args: object, **kwargs: object) -> object:
        ensure_running_as_operator()
        return func(*args, **kwargs)

    return wrapper  # type: ignore[return-value]
