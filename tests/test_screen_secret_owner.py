"""WS7: the screen-source secret is owned by the SERVICE operator, 0600.

The secret at /etc/meeting-scribe/screen-source.key is the only credential for
/api/ws/screen/source. It was owned by $SUDO_USER (e.g. installer running the
install via sudo), so the delladmin-run server could not read it and the HMAC
failed closed. The owner must be the provisioned operator account, at mode 0600
with the operator's own private group - never a shared admin group.
"""

from __future__ import annotations

from pathlib import Path

import meeting_scribe.cli.operator_ctx as operator_ctx
import meeting_scribe.cli.remote_desktop as rd


def test_secret_owner_resolves_provisioned_operator(monkeypatch) -> None:
    monkeypatch.setattr(operator_ctx, "operator_home", lambda: Path("/home/delladmin"))
    monkeypatch.setattr(operator_ctx, "operator_user", lambda: "delladmin")
    # Even when invoked via sudo from another login, the owner is the operator.
    monkeypatch.setenv("SUDO_USER", "installer")
    assert rd._secret_owner() == "delladmin"


def test_secret_owner_falls_back_on_dev_box(monkeypatch) -> None:
    # No provisioned operator account -> dev box: fall back to the invoker.
    monkeypatch.setattr(operator_ctx, "operator_home", lambda: None)
    monkeypatch.setenv("SUDO_USER", "installer")
    assert rd._secret_owner() == "installer"


def test_generate_secret_installs_0600_owned_by_operator(monkeypatch, tmp_path) -> None:
    sudo_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(rd, "_sudo", lambda *argv, **k: sudo_calls.append(argv))
    monkeypatch.setattr(rd, "_secret_owner", lambda: "delladmin")
    # Point the secret at a path that does NOT exist so the install branch runs.
    monkeypatch.setattr(rd, "_SECRET_PATH", tmp_path / "screen-source.key")

    rd._generate_secret()

    install = [c for c in sudo_calls if c and c[0] == "install"]
    assert install, "secret was not installed"
    argv = install[0]
    assert "-m" in argv and argv[argv.index("-m") + 1] == "0600"
    assert "-o" in argv and argv[argv.index("-o") + 1] == "delladmin"
    # Owner's own private group, never a shared admin group.
    assert "-g" in argv and argv[argv.index("-g") + 1] == "delladmin"
