"""Resilient fetch primitives (meeting_scribe.net).

All network I/O is mocked: these assert the resume flag, retry-on-drop, the
sha256 hard-gate (mismatch deletes the artifact and fails), and that a fully
verified download is atomically moved into place.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import MagicMock, patch

from meeting_scribe import net


def _writer(content: bytes):
    """A subprocess.run stand-in that writes ``content`` to curl's -o target."""

    def run(argv, **_k):
        out = Path(argv[argv.index("-o") + 1])
        out.write_bytes(content)
        return MagicMock(returncode=0, stderr="")

    return run


def test_resume_flag_and_atomic_success(tmp_path: Path) -> None:
    dest = tmp_path / "artifact.bin"
    body = b"hello-world" * 1000
    digest = hashlib.sha256(body).hexdigest()
    with patch("meeting_scribe.net.subprocess.run", side_effect=_writer(body)) as run:
        ok, detail = net.resumable_download(dest.as_uri(), dest, label="x", sha256=digest)
    assert ok, detail
    assert dest.read_bytes() == body
    assert not dest.with_name(dest.name + ".part").exists()  # atomic move, no leftover
    argv = run.call_args[0][0]
    assert "-C" in argv and argv[argv.index("-C") + 1] == "-"
    assert "--retry-all-errors" in argv


def test_sha_mismatch_is_hard_failure(tmp_path: Path) -> None:
    dest = tmp_path / "artifact.bin"
    with patch("meeting_scribe.net.subprocess.run", side_effect=_writer(b"tampered")):
        ok, detail = net.resumable_download(
            dest.as_uri(), dest, label="x", sha256="0" * 64, attempts=2
        )
    assert not ok
    assert "sha256 mismatch" in detail
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()


def test_retries_then_reports_real_error(tmp_path: Path) -> None:
    dest = tmp_path / "artifact.bin"
    calls: list = []

    def fail(argv, **_k):
        calls.append(1)
        return MagicMock(returncode=28, stderr="curl: (28) Connection timed out")

    with patch("meeting_scribe.net.subprocess.run", side_effect=fail):
        ok, detail = net.resumable_download(dest.as_uri(), dest, label="x", attempts=3)
    assert not ok
    assert len(calls) == 3
    assert "Connection timed out" in detail


def test_required_checksum_unavailable_fails_closed(tmp_path: Path) -> None:
    dest = tmp_path / "artifact.bin"
    with (
        patch("meeting_scribe.net.url_read", side_effect=OSError("dns")),
        patch("meeting_scribe.net.subprocess.run", side_effect=_writer(b"x")),
    ):
        ok, detail = net.resumable_download(
            dest.as_uri(), dest, label="x", sha256_url="http://h/sha"
        )
    assert not ok
    assert "checksum unavailable" in detail


def test_sha_from_checksum_text_forms() -> None:
    # bare digest (helm .sha256sum)
    assert net.sha_from_checksum_text("abc123\n", "helm.tgz") == "abc123"
    # multi-file (k3s sha256sum-arm64.txt)
    body = "deadbeef  k3s\nfeedface  k3s-arm64\n"
    assert net.sha_from_checksum_text(body, "k3s-arm64") == "feedface"


def test_url_read_retries(tmp_path: Path) -> None:
    calls: list = []

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"ok"

    def urlopen(req, timeout=0):
        # get.k3s.io 403s the default Python-urllib agent; the explicit UA is
        # load-bearing for k3s install, not cosmetic.
        assert req.get_header("User-agent") == net._USER_AGENT
        calls.append(1)
        if len(calls) < 2:
            raise OSError("flaky")
        return FakeResp()

    with (
        patch("meeting_scribe.net.urllib.request.urlopen", side_effect=urlopen),
        patch("meeting_scribe.net.time.sleep"),
    ):
        data = net.url_read("http://h/x", attempts=3)
    assert data == b"ok"
    assert len(calls) == 2
