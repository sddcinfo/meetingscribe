"""Journal-segment dataset extraction for judge_translation.

Extracted from judge_translation.py to keep that script under the
1000-line ceiling. Pure dataclass + journal parsing - no dependency on
the scoring/redaction code, so judge_translation.py imports these names
back at its top (one-way: everything depends on this module).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class Segment:
    """One translatable utterance from a meeting journal."""

    segment_id: str
    source_lang: str
    source_text: str
    target_lang: str
    candidate_translation: str
    context_before: str = ""
    context_after: str = ""


def load_journal_segments(journal_path: Path, *, context_radius: int = 3) -> list[Segment]:
    """Read a journal.jsonl, dedupe by latest revision, and yield a list
    of Segment dataclasses ready for scoring.

    Skips segments without a translation (e.g. monolingual-only or
    translation_failure status) - there's nothing to score there.
    """
    if not journal_path.exists():
        raise FileNotFoundError(journal_path)

    latest: dict[str, dict[str, Any]] = {}
    for line in journal_path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        sid = ev.get("segment_id")
        if not sid:
            continue
        cur = latest.get(sid)
        if cur is None or ev.get("revision", 0) >= cur.get("revision", 0):
            latest[sid] = ev

    sorted_events = sorted(latest.values(), key=lambda e: e.get("start_ms", 0))
    out: list[Segment] = []
    for i, ev in enumerate(sorted_events):
        translation = ev.get("translation") or {}
        if not isinstance(translation, dict):
            continue
        cand = (translation.get("text") or "").strip()
        if not cand:
            continue
        src = (ev.get("text") or "").strip()
        if not src:
            continue
        seg_id = ev.get("segment_id")
        if not seg_id:
            continue
        src_lang = ev.get("language") or "unknown"
        tgt_lang = translation.get("target_language") or _other_lang(src_lang)

        ctx_before = " ".join(
            (sorted_events[j].get("text") or "") for j in range(max(0, i - context_radius), i)
        ).strip()
        ctx_after = " ".join(
            (sorted_events[j].get("text") or "")
            for j in range(i + 1, min(len(sorted_events), i + 1 + context_radius))
        ).strip()

        out.append(
            Segment(
                segment_id=str(seg_id),
                source_lang=src_lang,
                source_text=src,
                target_lang=tgt_lang,
                candidate_translation=cand,
                context_before=ctx_before,
                context_after=ctx_after,
            )
        )
    return out


def _other_lang(lang: str) -> str:
    """Best-effort target inference for ja↔en (the only pair we gate on)."""
    return {"en": "ja", "ja": "en"}.get(lang, "en")
