"""Shared memory-backed store for lens preview frames + verdict + health.

The display sidecar (a separate process) writes captured lens frames here and
the meeting-scribe server reads them back to serve ``/api/admin/lens/*``. Both
sides resolve the SAME directory from a runtime root, so the handoff needs no
shared runtime, only this module's convention. Kept free of any meeting-scribe
import (the sidecar treats the server as an external service).

Storage is memory-backed, not durable: the root is a systemd ``RuntimeDirectory``
under ``%t`` (``/run/user/<uid>``, a tmpfs), passed to the sidecar as an env
path. That keeps the box's existing Privacy-Mode guarantee (no meeting content on
durable disk) with one unit directive instead of a bespoke wipe contract. Both
the sidecar's glasses unit and the server's own user unit run as the same user,
so they share ``/run/user/<uid>`` and resolve the identical path.

Frames are IMMUTABLE, ``frame_id``-keyed: each capture writes one new
``lens_<frame_id>.<ext>`` via temp-file + ``os.replace`` and is never rewritten,
so a concurrent replace can never swap the bytes under an in-flight read. A tiny
ring keeps only the newest K frames. ``manifest.json`` names the newest frame and
its verdict; ``health.json`` is written separately (a fresh screenshot is not
proof a translation line was written, so write-health is tracked on its own).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

# Runtime-dir leaf both units agree on under ``%t`` / ``$XDG_RUNTIME_DIR``.
_RUNTIME_SUBDIR = "meeting-scribe-lens"

MANIFEST_NAME = "manifest.json"
HEALTH_NAME = "health.json"

# Only hex frame ids are ever minted or accepted, so a frame_id from a request
# can never traverse out of the lens directory.
_FRAME_ID_RE = re.compile(r"\A[0-9a-f]{4,64}\Z")
_FRAME_FILE_RE = re.compile(r"\Alens_([0-9a-f]{4,64})\.(png|jpg)\Z")

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"


def _valid_segment(value: str) -> bool:
    """A single benign path segment (mirrors ``ephemeral.meeting_root``'s guard)."""
    return bool(value) and value not in (".", "..") and not set(value) & set("/\\\x00")


def runtime_root() -> Path:
    """Resolve the memory-backed lens root shared by the sidecar + server.

    ``SCRIBE_LENS_RUNTIME_ROOT`` (pinned by the glasses unit) wins; else the
    per-user tmpfs ``$XDG_RUNTIME_DIR/meeting-scribe-lens`` (set for every
    ``systemctl --user`` service); else a temp fallback for a manual/dev run. The
    fallback is only reached with neither env set, which never happens under a
    user unit, so real frames never land on plain disk.
    """
    env = os.environ.get("SCRIBE_LENS_RUNTIME_ROOT")
    if env:
        return Path(env)
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return Path(xdg) / _RUNTIME_SUBDIR
    return Path(tempfile.gettempdir()) / _RUNTIME_SUBDIR


def lens_dir(root: str | os.PathLike[str], meeting_id: str) -> Path:
    """One meeting's lens directory under the runtime ``root``.

    Never joins a durable meetings root, so a lens frame can never resolve under
    the meeting tree. Raises on a non-benign id so a client-supplied meeting id
    cannot walk out of the runtime root.
    """
    if not _valid_segment(meeting_id):
        raise ValueError(f"invalid meeting id: {meeting_id!r}")
    return Path(root) / meeting_id


def detect_mime(data: bytes) -> str | None:
    """Return ``image/png`` or ``image/jpeg`` sniffed from the leading bytes.

    None for anything else so a caller refuses to serve an unrecognized blob
    (the spike proved a PNG, but the glasses could answer with a JPEG, so the
    type is detected per-frame rather than hardcoded).
    """
    if data[:8] == _PNG_MAGIC:
        return "image/png"
    if data[:3] == _JPEG_MAGIC:
        return "image/jpeg"
    return None


def _ext_for_mime(mime: str) -> str:
    return "png" if mime == "image/png" else "jpg"


@dataclass(frozen=True)
class Verdict:
    """The best-effort OCR quality-check outcome recorded with a captured frame."""

    verdict: str  # ok | mismatch | unavailable
    score: float | None = None
    delivered_ref: str | None = None  # the delivered seq the frame was scored against

    def as_dict(self) -> dict:
        return {"verdict": self.verdict, "score": self.score, "delivered_ref": self.delivered_ref}


def new_frame_id() -> str:
    return secrets.token_hex(12)


def _atomic_write(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` atomically (temp in the same dir + replace), 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=path.suffix)
    try:
        os.write(fd, data)
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def publish_frame(
    directory: Path,
    *,
    meeting_id: str,
    image: bytes,
    verdict: Verdict,
    ring_size: int = 5,
) -> dict | None:
    """Publish one captured frame + manifest into ``directory``; return the manifest.

    Writes ``lens_<frame_id>.<ext>`` (immutable) then ``manifest.json`` pointing
    at it, both atomically, then evicts frames beyond ``ring_size``. Returns None
    (writes nothing) when the bytes are not a recognized image, so a garbled
    capture never becomes a served artifact.
    """
    mime = detect_mime(image)
    if mime is None:
        return None
    frame_id = new_frame_id()
    frame_name = f"lens_{frame_id}.{_ext_for_mime(mime)}"
    _atomic_write(directory / frame_name, image)
    manifest = {
        "frame_id": frame_id,
        "ts": time.time(),
        "meeting_id": meeting_id,
        "mime": mime,
        "verdict": verdict.as_dict(),
    }
    _atomic_write(directory / MANIFEST_NAME, json.dumps(manifest).encode("utf-8"))
    _evict(directory, keep=ring_size)
    return manifest


def write_health(directory: Path, health: dict) -> None:
    """Publish the write-health record (separate from any frame)."""
    _atomic_write(directory / HEALTH_NAME, json.dumps(health).encode("utf-8"))


def _read_json(path: Path) -> dict | None:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def read_manifest(directory: Path) -> dict | None:
    """Load the current frame manifest, or None when nothing is published yet."""
    return _read_json(directory / MANIFEST_NAME)


def read_health(directory: Path) -> dict | None:
    """Load the current write-health record, or None when none exists yet."""
    return _read_json(directory / HEALTH_NAME)


def _frame_files(directory: Path) -> list[Path]:
    try:
        entries = list(directory.iterdir())
    except OSError:
        return []
    return [p for p in entries if _FRAME_FILE_RE.match(p.name)]


def _evict(directory: Path, *, keep: int) -> None:
    """Keep only the newest ``keep`` frame files; unlink the rest (bounds growth)."""
    frames = _frame_files(directory)
    if len(frames) <= keep:
        return
    frames.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in frames[keep:]:
        try:
            stale.unlink()
        except OSError:
            pass


def frame_path(directory: Path, frame_id: str) -> Path | None:
    """Path of the immutable frame file for ``frame_id`` if it still exists.

    None for an unknown/evicted id or a non-hex id (never a traversal): the
    route turns None into 404 so a stale id cannot read an arbitrary file.
    """
    if not _FRAME_ID_RE.match(frame_id):
        return None
    for ext in ("png", "jpg"):
        candidate = directory / f"lens_{frame_id}.{ext}"
        if candidate.exists():
            return candidate
    return None


def wipe_dir(directory: Path) -> None:
    """Remove one meeting's lens directory (best-effort, idempotent)."""
    shutil.rmtree(directory, ignore_errors=True)


def wipe_root(root: str | os.PathLike[str]) -> None:
    """Remove every meeting's lens artifacts under the runtime root (startup)."""
    shutil.rmtree(Path(root), ignore_errors=True)
