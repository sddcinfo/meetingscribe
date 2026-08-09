"""The shared privileged-read seam: plain open, then ``sudo -n cat`` fallback.

Root-owned config the operator-run server must READ (netplan 90-NM-*.yaml, the NM
keyfiles) is 0600 root, so a bare ``open`` is denied and the caller silently
no-ops. ``read_text_privileged`` mirrors the leases seam: plain read first, then
``sudo -n cat`` on a denied read, ``None`` on any failure (fail-safe), and NO
privileged spawn for a merely-missing file.
"""

from __future__ import annotations

import subprocess

import meeting_scribe.server_support.privileged_read as pr

_BODY = "uuid=abc\nssid=Dell Meeting\n"


def test_plain_read_when_open_succeeds(tmp_path, monkeypatch) -> None:
    f = tmp_path / "readable.yaml"
    f.write_text(_BODY)
    ran: list = []
    monkeypatch.setattr(pr.subprocess, "run", lambda *a, **k: ran.append(1))
    assert pr.read_text_privileged(str(f)) == _BODY
    assert ran == []  # no privileged spawn when the direct read works


def test_falls_back_to_sudo_when_open_denied(monkeypatch) -> None:
    calls: list[list[str]] = []

    def _denied_open(*_a, **_k):
        raise PermissionError(13, "Permission denied")

    def _fake_run(argv, **_k):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, returncode=0, stdout=_BODY, stderr="")

    monkeypatch.setattr("builtins.open", _denied_open)
    monkeypatch.setattr(pr.subprocess, "run", _fake_run)

    assert pr.read_text_privileged("/etc/netplan/90-NM-x.yaml") == _BODY
    assert calls and calls[0][:3] == ["sudo", "-n", "cat"]


def test_missing_file_skips_sudo(monkeypatch) -> None:
    ran: list = []
    monkeypatch.setattr(pr.subprocess, "run", lambda *a, **k: ran.append(1))
    assert pr.read_text_privileged("/no/such/file") is None
    assert ran == []  # a missing file is not worth a privileged escalation


def test_none_when_sudo_fails(monkeypatch) -> None:
    def _denied_open(*_a, **_k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("builtins.open", _denied_open)
    monkeypatch.setattr(
        pr.subprocess,
        "run",
        lambda argv, **_k: subprocess.CompletedProcess(argv, returncode=1, stdout="", stderr="x"),
    )
    assert pr.read_text_privileged("/root-only/file") is None
