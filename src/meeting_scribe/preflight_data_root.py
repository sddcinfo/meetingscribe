"""Preflight checks split out of :mod:`meeting_scribe.preflight`.

That file sits at the per-file line ceiling, so cohesive checks live here and are
registered back into its check tuples: the Phase-0 CODE / DATA / CONFIG
separation gate (``PHASE_0_CHECKS``) and the Phase-6 lens-OCR data check
(``DEMO_CHECKS``).
"""

from __future__ import annotations

import shutil
import subprocess
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from meeting_scribe.preflight import CheckContext, CheckResult


def _check_data_root_durable(ctx: CheckContext) -> CheckResult:
    """Enforce the CODE/DATA/CONFIG separation invariant - *conditionally*, so it
    never bricks an unmigrated box (this runs on every boot + during k3s enable).

    * stamp present but DATA resolves INSIDE the code tree → genuine
      inconsistency → hard fail.
    * resolved meetings/diagnostics root not writable → hard fail (with
      remediation). The resolver already falls back to a usable legacy root when
      the durable default is unusable, so this only fires when nothing usable
      exists (e.g. a fresh box that skipped provisioning).
    * DATA inside the repo with NO stamp → legacy/unmigrated → allowed (warn).
    """
    from meeting_scribe import paths
    from meeting_scribe.preflight import CheckResult

    t0 = time.monotonic()

    def result(passed: bool, detail: str, *, warn: bool = False) -> CheckResult:
        return CheckResult(
            name="data_root_durable",
            passed=passed,
            detail=detail,
            phase=0,
            duration_ms=int((time.monotonic() - t0) * 1000),
            warn_only=warn,
        )

    root = paths.resolve_data_root()
    meetings = paths.meetings_dir()
    diagnostics = paths.diagnostics_dir()
    stamp = paths.read_stamp()
    inside_repo = paths.is_inside_project_root(root)

    if stamp is not None and inside_repo:
        return result(
            False,
            f"durable-root stamp ({paths.stamp_file()}) is set but DATA resolves inside the "
            f"code tree ({root}) - refusing. Fix SCRIBE_DATA_ROOT or the stamp.",
        )

    for label, d in (("meetings", meetings), ("diagnostics", diagnostics)):
        if not paths.is_writable_dir(d):
            return result(
                False,
                f"{label} root {d} is not writable by the service user - provision it "
                "(`meeting-scribe host-setup`) and retry.",
            )

    detail = f"data_root={root} meetings={meetings}"
    if inside_repo:
        return result(True, f"legacy in-repo DATA (pre-migration): {detail}", warn=True)
    return result(True, detail)


async def _check_lens_ocr_langs(_ctx: CheckContext) -> CheckResult:
    """Lens OCR read-back needs tesseract with jpn + eng data (best-effort).

    Warn-only: absent, the live lens preview still works and the OCR verdict
    reads "unavailable", so a missing binary or language pack must never fail
    the demo gate. Covers a fresh bootstrap (host-setup installs the apt
    packages) and an upgrade (the packages are re-checked here).
    """
    from meeting_scribe.preflight import CheckResult

    t0 = time.monotonic()

    def _result(passed: bool, detail: str) -> CheckResult:
        return CheckResult(
            name="lens_ocr_langs",
            passed=passed,
            detail=detail,
            phase=2,
            duration_ms=int((time.monotonic() - t0) * 1000),
            warn_only=True,
            hardware_required=False,
        )

    tesseract = shutil.which("tesseract")
    if tesseract is None:
        return _result(
            False,
            "tesseract not installed - lens OCR verdict will be 'unavailable' (run host-setup)",
        )
    try:
        proc = subprocess.run(  # noqa: S603
            [tesseract, "--list-langs"], capture_output=True, text=True, timeout=10, check=False
        )
    except Exception as exc:
        return _result(False, f"tesseract --list-langs failed: {exc}")
    langs = set(proc.stdout.split())
    missing = [code for code in ("jpn", "eng") if code not in langs]
    if missing:
        return _result(
            False,
            f"tesseract missing language data: {', '.join(missing)} (apt install tesseract-ocr-jpn)",
        )
    return _result(True, "tesseract jpn+eng data present for lens OCR")
