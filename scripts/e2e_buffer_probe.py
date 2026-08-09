"""Authenticated wrapper for the e2e meeting-lag harness.

Mints the deterministic local admin password in-process (never printed)
and runs benchmarks.e2e_meeting_lag against the target instance. Used by
the ASR buffer-shrink probe to measure utterance-end -> translation lag
on the dev sidecar at different SCRIBE_ASR_BUFFER_SECONDS settings.

Usage (from the instance's own clone, with its SCRIBE_INSTANCE env):
    python scripts/e2e_buffer_probe.py [--scribe-url https://127.0.0.1:8080]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from benchmarks.e2e_meeting_lag import run

from meeting_scribe.setup_state import _mint_admin_password


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--scribe-url", default="https://127.0.0.1:8080")
    p.add_argument("--threshold-ms", type=float, default=8000.0)
    p.add_argument("--wav", type=Path, default=None, help="Override the default fixture WAV.")
    args = p.parse_args()

    result = asyncio.run(
        run(
            args.scribe_url,
            args.threshold_ms,
            True,  # json_only
            admin_password=_mint_admin_password(),
            wav_path=args.wav,
        )
    )
    return 0 if result.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
