"""Resilient network fetch helpers for appliance bring-up over flaky uplinks.

Captive / hotel uplinks routinely drop a connection partway through a transfer.
A plain ``curl --retry`` restarts every attempt from byte 0, so a large artifact
never finishes on such a link (pip's wheels succeed because pip resumes). These
helpers resume across drops, verify integrity, and only move a fully verified
file into place.

Three primitives:
* ``resumable_download`` - large binaries/tarballs: temp file + ``curl -C -``
  resume + retry loop + sha256 hard-verify + atomic replace.
* ``url_read`` - small reads (GPG keys, ``.list`` files, checksums): fresh retry.
* ``verify_sha256`` - streaming digest check.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import time
import urllib.request
from pathlib import Path

import click


def verify_sha256(path: Path, expected: str) -> bool:
    """True if ``path`` hashes to ``expected`` (case-insensitive hex)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower() == expected.strip().lower()


# Some vendor CDNs (get.k3s.io's WAF, observed 2026-07-02) reject the default
# ``Python-urllib/N.N`` agent with HTTP 403, so every read identifies itself
# with an explicit product UA instead.
_USER_AGENT = "meeting-scribe/1.0 (+https://github.com/sddcinfo/meetingscribe)"


def url_read(url: str, *, attempts: int = 3, timeout: int = 60) -> bytes:
    """Read a small URL (GPG key, ``.list``, checksum) with fresh retries.

    No resume: at KB scale a clean re-fetch is simpler and safer than a range
    request. Raises ``OSError`` after the last attempt.
    """
    last: Exception | None = None
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})  # noqa: S310
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                return resp.read()
        except Exception as e:
            last = e
            if attempt < attempts:
                time.sleep(attempt * 2)
    raise OSError(f"failed to read {url} after {attempts} attempts: {last}")


def sha_from_checksum_text(text: str, artifact: str) -> str | None:
    """Pull the sha256 for ``artifact`` from a checksum file body.

    Handles a bare single-line digest (helm's ``.sha256sum``) and the multi-file
    ``<sha>  name`` / ``<sha> *name`` form (k3s's ``sha256sum-arm64.txt``).
    """
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        if len(parts) == 1:
            return parts[0]
        name = parts[-1].lstrip("*")
        if Path(name).name == artifact or name.endswith(artifact):
            return parts[0]
    return None


def resumable_download(
    url: str,
    dest: Path,
    *,
    label: str,
    sha256: str | None = None,
    sha256_url: str | None = None,
    sha_asset: str | None = None,
    attempts: int = 6,
    max_time: int = 600,
    executable: bool = False,
) -> tuple[bool, str]:
    """Fetch ``url`` to ``dest``, resuming across drops, verifying integrity.

    Downloads to a sibling ``.part`` file so an interrupted transfer never leaves
    a half-written artifact at ``dest``. ``-C -`` resumes from the bytes already
    on disk; the outer loop lets partial progress accumulate across drops. When a
    checksum is given (``sha256`` literal, or ``sha256_url`` pointing at a
    checksum file whose ``sha_asset`` line we parse), the file is hard-verified
    before an atomic ``os.replace`` into place; a mismatch or an unreachable
    required checksum is a failure, never a silent pass. Returns (ok, detail).
    """
    dest = Path(dest)
    part = dest.with_name(dest.name + ".part")

    expected = sha256
    if expected is None and sha256_url is not None:
        try:
            body = url_read(sha256_url).decode()
        except OSError as e:
            return False, f"{label}: required checksum unavailable ({e})"
        artifact = sha_asset or Path(url).name
        expected = sha_from_checksum_text(body, artifact)
        if not expected:
            return False, f"{label}: no checksum for {artifact} in {sha256_url}"

    last_err = "no attempts run"
    for attempt in range(1, attempts + 1):
        try:
            result = subprocess.run(  # noqa: S603
                [  # noqa: S607
                    "curl",
                    "-fSL",
                    "-C",
                    "-",
                    "--retry",
                    "3",
                    "--retry-delay",
                    "5",
                    "--retry-all-errors",
                    "--connect-timeout",
                    "30",
                    "--max-time",
                    str(max_time),
                    "-o",
                    str(part),
                    url,
                ],
                capture_output=True,
                text=True,
                timeout=max_time + 60,
            )
        except subprocess.TimeoutExpired:
            last_err = "curl timed out"
        else:
            if result.returncode == 0:
                if expected is not None and not verify_sha256(part, expected):
                    # A clean full download that fails the hash is either a bad
                    # mirror or a resume that appended onto stale bytes. Drop it
                    # and retry from scratch; only the LAST mismatch is fatal.
                    part.unlink(missing_ok=True)
                    last_err = f"sha256 mismatch (expected {expected[:12]}...)"
                    if attempt < attempts:
                        click.echo(f"  {label}: attempt {attempt} {last_err}; re-downloading ...")
                        continue
                    return False, f"{label}: {last_err}"
                if executable:
                    part.chmod(0o755)
                os.replace(part, dest)
                size_mb = dest.stat().st_size // 1024 // 1024
                return True, f"{label} downloaded ({size_mb} MB)"
            stderr = (result.stderr or "").strip()
            last_err = stderr.splitlines()[-1] if stderr else f"curl exit {result.returncode}"
            # exit 33 = server refused the byte-range; drop the partial, restart clean.
            if result.returncode == 33:
                part.unlink(missing_ok=True)
        if attempt < attempts:
            click.echo(f"  {label}: attempt {attempt} failed ({last_err}); resuming ...")
    part.unlink(missing_ok=True)
    return False, f"{label} download failed after retries: {last_err}"
