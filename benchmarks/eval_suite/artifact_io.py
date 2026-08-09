"""Path resolution + the sensitive-data writer guard for the eval-suite.

Hard rule (user constraint): no transcript / translation text ever lands in the
repo worktree, and absolutely never in the public mirror. Enforcement is
fail-closed and layered:

* Raw artifacts (which carry verbatim text + examples) default OFF-repo under
  ``$SDDC_EVAL_RESULTS`` / ``$SDDC_EVAL_REFS`` (``/data/meeting-scribe/...``).
* :func:`write_json` refuses to persist any object containing a sensitive key
  (text / source_text / source_en / translated / reference_ja / reference_text)
  to a path inside the repo worktree, even if a caller points it there.
* ``.gitignore`` blocks the eval data paths as a third layer.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

# Keys whose presence means an object carries verbatim meeting content.
SENSITIVE_KEYS = frozenset(
    {"text", "source_text", "source_en", "translated", "reference_ja", "reference_text"}
)


def repo_root() -> Path:
    """The meeting-scribe repo worktree root (this file is benchmarks/eval_suite/)."""
    return Path(__file__).resolve().parents[2]


def _env_path(var: str, default: str) -> Path:
    return Path(os.environ.get(var) or default).resolve()


def results_root() -> Path:
    return _env_path("SDDC_EVAL_RESULTS", "/data/meeting-scribe/eval-results")


def refs_root() -> Path:
    return _env_path("SDDC_EVAL_REFS", "/data/meeting-scribe/eval-refs")


def is_under_repo(path: Path) -> bool:
    try:
        Path(path).resolve().relative_to(repo_root())
        return True
    except ValueError:
        return False


def contains_sensitive(obj: Any) -> str | None:
    """Return the first sensitive key found anywhere in ``obj``, else None."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in SENSITIVE_KEYS and v not in (None, "", [], {}):
                return k
            found = contains_sensitive(v)
            if found:
                return found
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            found = contains_sensitive(item)
            if found:
                return found
    return None


class SensitiveWriteRefused(RuntimeError):
    """Raised when a text-bearing artifact would be written inside the repo."""


def write_json(path: Path, obj: Any) -> Path:
    """Write JSON, refusing sensitive content under the repo worktree."""
    path = Path(path)
    if is_under_repo(path):
        key = contains_sensitive(obj)
        if key is not None:
            raise SensitiveWriteRefused(
                f"refusing to write artifact with sensitive key '{key}' under the "
                f"repo at {path}. Raw artifacts must go off-repo "
                f"($SDDC_EVAL_RESULTS, default /data/meeting-scribe/eval-results)."
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2))
    return path


def write_text(path: Path, text: str) -> Path:
    """Write a text file (e.g. report.md). Always allowed; callers must ensure
    report bodies are text-free aggregates (numbers/gates, no transcript)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path
