"""Crash-safe relocation of DATA (meetings/diagnostics) out of the code tree.

Part of the CODE / DATA / CONFIG separation (see :mod:`meeting_scribe.paths`).
Historically meetings/ and diagnostics/ lived inside the repo checkout; this
module moves them to the durable root and writes the durable-root stamp, so a
later code wipe / re-clone (or a rollback) never strands recordings.

Two entrypoints:

* :func:`run_startup_self_heal` - runs at service startup BEFORE serving (so it
  is inherently idle). It migrates legacy in-repo DATA to the resolved durable
  root *on divergence*, and - "stamp-on-establish" - writes the durable-root
  stamp whenever the service is about to serve from a durable (outside-repo)
  root, whether that root was reached by migration or by a fresh provision.
* :func:`scan_busy` - on-disk idle check used by the upgrade flow's idle gate.

Crash-safety
------------
The cross-filesystem move stages a copy ON THE DESTINATION FILESYSTEM, fsyncs +
verifies it, atomically renames it into place, and only then (after the stamp is
written) garbage-collects the source. A crash at any point leaves either the
intact source (re-resolve + re-run) or the verified destination - never a
half-written authoritative tree. The same-filesystem case is a single atomic
``os.rename`` (a move, never a recreate).
"""

from __future__ import annotations

import errno
import logging
import os
import shutil
from pathlib import Path

from meeting_scribe import paths
from meeting_scribe.storage_recovery import _is_reprocess_active

logger = logging.getLogger(__name__)


class MigrationError(RuntimeError):
    """Raised when a DATA migration fails verification (fail-closed)."""


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _has_data(path: Path) -> bool:
    """True if ``path`` is a directory containing at least one entry."""
    try:
        return path.is_dir() and any(path.iterdir())
    except OSError:
        return False


def _tree_stats(root: Path) -> tuple[int, int]:
    """(file count, total bytes) for verification."""
    files = 0
    size = 0
    for f in root.rglob("*"):
        if f.is_file() and not f.is_symlink():
            files += 1
            size += f.stat().st_size
    return files, size


# --------------------------------------------------------------------------
# the move
# --------------------------------------------------------------------------
def migrate_tree(src: Path, dst: Path) -> None:
    """Move ``src`` → ``dst`` crash-safely. Idempotent; leaves ``src`` in place
    for the cross-fs case (the caller GCs it AFTER the stamp is written).

    No-op when ``src`` has no data or ``dst`` already holds data.
    """
    if not _has_data(src):
        return
    if _has_data(dst):
        return  # already migrated (idempotent)

    dst.parent.mkdir(parents=True, exist_ok=True)

    # Fast path: same filesystem → one atomic rename (a real move).
    try:
        if dst.exists():
            dst.rmdir()  # only reached when dst is an empty dir
        os.rename(src, dst)
        logger.info("Migrated DATA %s -> %s (same-fs rename)", src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise

    # Cross-filesystem: stage on the destination fs, verify, then cut over.
    staging = dst.parent / (dst.name + ".migrating")
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(src, staging, symlinks=True)
    os.sync()
    if _tree_stats(src) != _tree_stats(staging):
        shutil.rmtree(staging, ignore_errors=True)
        msg = f"migration verification failed: {src} != {staging}"
        raise MigrationError(msg)
    if dst.exists():
        dst.rmdir()
    os.rename(staging, dst)
    os.sync()
    logger.info("Migrated DATA %s -> %s (cross-fs copy+verify+cutover)", src, dst)
    # Source intentionally NOT removed here - GC happens after the stamp.


def _gc_migrated_source(src: Path, dst: Path) -> None:
    """Remove a now-redundant source tree (only once ``dst`` holds the data)."""
    if src.exists() and _has_data(dst):
        shutil.rmtree(src, ignore_errors=True)


# --------------------------------------------------------------------------
# startup self-heal + stamp-on-establish
# --------------------------------------------------------------------------
def run_startup_self_heal() -> None:
    """Migrate legacy in-repo DATA onto the resolved durable root (on
    divergence) and stamp the durable root. Runs before serving.

    No-op when the resolved root is inside the code tree (R1 legacy / dev /
    unprovisioned R2 fallback) - those states stay pre-migration and unstamped,
    keeping R1 the rollback floor.
    """
    # Explicit meetings-dir override (dev sidecar / test isolation) means "use
    # exactly this location" - never relocate or stamp. The dev worktree's
    # meetings/ may even symlink the primary's, so migrating here would move the
    # production tree. Hard skip.
    if os.environ.get("SCRIBE_MEETINGS_DIR"):
        return

    target_root = paths.resolve_data_root()

    # Only durable (outside-repo) roots get migrated/stamped.
    if paths.is_inside_project_root(target_root):
        return

    target_meetings = target_root / "meetings"
    target_diag = target_root / "diagnostics"
    legacy_meetings = paths.legacy_meetings_dir()
    legacy_diag = paths.legacy_data_root() / "diagnostics"

    # If the durable root somehow isn't writable (e.g. an explicit
    # SCRIBE_DATA_ROOT pointing at a root-owned path), defer rather than crash -
    # the preflight surfaces remediation and the resolver keeps serving legacy.
    if not paths.is_writable_dir(target_root):
        logger.warning(
            "durable DATA root %s is not writable; deferring migration/stamp", target_root
        )
        return

    migrate_tree(legacy_meetings, target_meetings)
    migrate_tree(legacy_diag, target_diag)

    # Stamp-on-establish: record the durable root BEFORE GC of the source so a
    # crash after the stamp still resolves to the verified destination.
    if paths.read_stamp() != target_root:
        paths.write_stamp(target_root)
        logger.info("Wrote durable-root stamp -> %s", target_root)

    _gc_migrated_source(legacy_meetings, target_meetings)
    _gc_migrated_source(legacy_diag, target_diag)


# --------------------------------------------------------------------------
# idle gate (for the explicit-stop upgrade path)
# --------------------------------------------------------------------------
def scan_busy(meetings_dir: Path | None = None) -> list[str]:
    """Return human-readable reasons the meetings tree is mid-flight (empty =
    idle). Covers CLI reprocess locks and in-flight Phase-B/finalize sidecars -
    the durable on-disk markers an in-memory ``state.current_meeting`` check
    cannot see from a separate upgrader process.
    """
    root = meetings_dir or paths.meetings_dir()
    reasons: list[str] = []
    if not root.is_dir():
        return reasons
    for meeting_dir in root.iterdir():
        if not meeting_dir.is_dir():
            continue
        if _is_reprocess_active(meeting_dir):
            reasons.append(f"reprocess in progress: {meeting_dir.name}")
        if (meeting_dir / "phase_b_progress.json").exists():
            reasons.append(f"finalize (Phase B) in progress: {meeting_dir.name}")
        if (meeting_dir / "finalize_context.json").exists():
            reasons.append(f"finalize context present: {meeting_dir.name}")
    return reasons
