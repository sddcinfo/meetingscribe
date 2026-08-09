"""Effective TARGET diarization state for an operation.

Keying diarization off the currently-deployed Helm release is wrong: enabling it
on a box that is currently running with it off would read the live state (False)
and skip the gated pyannote closure. Callers must instead ask for the operation's
TARGET state, resolved here in precedence order:

    explicit deploy flag  >  values/overlay inputs  >  persisted intent  >  chart default

Deploy/install resolves the effective choice and persists it (``persist_intent``)
as the FIRST action of the deploy path, before any predeploy gate can fail, so a
later status or remediation run reads the box's intended config rather than the
chart default. ``_helm_pyannote_enabled`` (what is currently LIVE) is a different
question and must not be used for target decisions.

The persisted record is a tiny durable file (atomic temp+replace) under the data
root, not a ConfigMap: it must be readable even when the cluster is down (so a
post-failure ``versions``/``remediate`` run still sees the intent) and must
survive a cluster wipe.
"""

from __future__ import annotations

import os
from pathlib import Path

from meeting_scribe import paths

# The scribe chart defaults pyannote.enabled to false (diarization is opt-in via
# --enable-diarization because it needs a HuggingFace EULA acceptance). The drift
# guard test asserts this still matches helm/meeting-scribe/values.yaml.
_CHART_DEFAULT_DIARIZATION = False


def _intent_path() -> Path:
    return paths.data_root() / "state" / "diarization-intent"


def read_persisted_intent() -> bool | None:
    """The last persisted target choice, or None if never written."""
    try:
        raw = _intent_path().read_text().strip().lower()
    except OSError, FileNotFoundError:
        return None
    if raw == "true":
        return True
    if raw == "false":
        return False
    return None


def persist_intent(enabled: bool) -> None:
    """Atomically record the target diarization choice so status/remediation can
    read the box's intent even after a failed deploy or a cluster wipe."""
    target = _intent_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text("true" if enabled else "false")
    os.replace(tmp, target)


def target_diarization_enabled(
    *, explicit_flag: bool | None = None, values_inputs: bool | None = None
) -> bool:
    """Resolve the effective target diarization state by precedence.

    Pass ``explicit_flag=None`` (NOT a defaulted ``False``) when the operator did
    not supply the flag, so persisted intent / chart default can win. Same for
    ``values_inputs``.
    """
    if explicit_flag is not None:
        return explicit_flag
    if values_inputs is not None:
        return values_inputs
    persisted = read_persisted_intent()
    if persisted is not None:
        return persisted
    return _CHART_DEFAULT_DIARIZATION
