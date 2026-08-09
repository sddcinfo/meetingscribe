"""Shared speaker-name normalization for summary.json readers.

The LLM bakes literal ``Speaker N`` labels into every prose field of
``summary.json`` at generation time. When an operator later renames a
cluster (``detected_speakers.json[].display_name``), every consumer of
the summary must rewrite those labels on read or persist - otherwise
the webpage, the email export, and the meetings-list preview drift
apart.

This module is the single source of truth for that rewrite. Used by:

* ``GET /api/meetings/{id}/summary`` (read path, applies on every call)
* ``_propagate_rename`` in ``routes/speaker.py`` (write path, persists
  the corrected text back to ``summary.json`` so subsequent direct
  readers also see the rename)
* ``meeting_to_email_html`` in ``export.py`` (same applied state as
  the on-screen summary)

The replacement uses a **word-boundary** regex so ``Speaker 3`` does
not match inside ``Speaker 30``. The previous inline implementation
in ``meeting_crud.py`` used naive ``str.replace()`` which had this
bug for any meeting with >=10 clusters.
"""

from __future__ import annotations

import json
import logging
import re
from copy import deepcopy
from pathlib import Path

logger = logging.getLogger(__name__)

_SPEAKER_LITERAL_RE = re.compile(r"\bSpeaker\s+(\d+)\b")


def build_name_map(meeting_dir: Path) -> dict[str, str]:
    """Map ``"Speaker N"`` → operator-assigned display name.

    Reads ``detected_speakers.json`` and emits an entry only when the
    current ``display_name`` differs from the placeholder
    ``f"Speaker {seq_index}"``. Missing file, malformed JSON, or
    no renames → empty dict (callers treat that as no-op).

    The placeholder keys on ``seq_index``, not the raw ``cluster_id``:
    ``_generate_speaker_data`` stamps the first-seen ``seq_index`` (1..N)
    over ``cluster_id`` in the rewritten journal, so the summary text the
    LLM produced contains ``Speaker {seq_index}``, while the raw
    ``cluster_id`` on the speaker entry can be 100+ from the pseudo-cluster
    fallback. Keying on ``cluster_id`` would build ``Speaker 100 → Alice``
    against a summary that only ever says ``Speaker 1``, so the rename would
    never land. Legacy files predating ``seq_index`` fall back to
    ``cluster_id`` (which equalled the label for those meetings).
    """
    speakers_path = meeting_dir / "detected_speakers.json"
    if not speakers_path.exists():
        return {}
    try:
        speakers = json.loads(speakers_path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("name_map: failed to read %s: %s", speakers_path, exc)
        return {}

    name_map: dict[str, str] = {}
    for s in speakers:
        label_id = s.get("seq_index")
        if label_id is None:
            label_id = s.get("cluster_id")
        if label_id is None:
            continue
        current = (s.get("display_name") or "").strip()
        placeholder = f"Speaker {label_id}"
        if current and current != placeholder:
            name_map[placeholder] = current
    return name_map


def _sub_string(text: str, name_map: dict[str, str]) -> str:
    """Rewrite ``Speaker N`` literals using ``name_map``.

    Word-boundary aware so ``Speaker 3`` does not match inside
    ``Speaker 30``. Unknown cluster ids pass through unchanged.
    """
    if not text or not name_map:
        return text

    def _repl(m: re.Match[str]) -> str:
        placeholder = f"Speaker {m.group(1)}"
        return name_map.get(placeholder, m.group(0))

    return _SPEAKER_LITERAL_RE.sub(_repl, text)


def apply_speaker_corrections(summary: dict, name_map: dict[str, str]) -> dict:
    """Return a copy of ``summary`` with every speaker-label string
    rewritten using ``name_map``.

    Field allowlist (every user-visible string that can contain a
    ``Speaker N`` literal):

    * ``executive_summary``
    * ``topics[].title``, ``topics[].description``
    * ``key_insights[].title``, ``key_insights[].description``,
      ``key_insights[].speakers[]``
    * ``action_items[].task``, ``action_items[].assignee``
    * ``decisions[]``
    * ``key_quotes[].text``, ``key_quotes[].speaker``,
      ``key_quotes[].context``
    * ``speaker_stats[].name``

    Explicitly **not** rewritten: ``named_entities.*`` (these are
    extracted real names, not speaker IDs), ``metadata.*``.
    """
    if not name_map:
        return summary

    out = deepcopy(summary)

    if isinstance(out.get("executive_summary"), str):
        out["executive_summary"] = _sub_string(out["executive_summary"], name_map)

    for topic in out.get("topics") or []:
        if isinstance(topic, dict):
            if isinstance(topic.get("title"), str):
                topic["title"] = _sub_string(topic["title"], name_map)
            if isinstance(topic.get("description"), str):
                topic["description"] = _sub_string(topic["description"], name_map)

    for insight in out.get("key_insights") or []:
        if isinstance(insight, dict):
            if isinstance(insight.get("title"), str):
                insight["title"] = _sub_string(insight["title"], name_map)
            if isinstance(insight.get("description"), str):
                insight["description"] = _sub_string(insight["description"], name_map)
            speakers = insight.get("speakers")
            if isinstance(speakers, list):
                insight["speakers"] = [
                    _sub_string(s, name_map) if isinstance(s, str) else s for s in speakers
                ]

    for item in out.get("action_items") or []:
        if isinstance(item, dict):
            if isinstance(item.get("task"), str):
                item["task"] = _sub_string(item["task"], name_map)
            if isinstance(item.get("assignee"), str):
                item["assignee"] = _sub_string(item["assignee"], name_map)

    if isinstance(out.get("decisions"), list):
        out["decisions"] = [
            _sub_string(d, name_map) if isinstance(d, str) else d for d in out["decisions"]
        ]

    for quote in out.get("key_quotes") or []:
        if isinstance(quote, dict):
            if isinstance(quote.get("text"), str):
                quote["text"] = _sub_string(quote["text"], name_map)
            if isinstance(quote.get("speaker"), str):
                quote["speaker"] = _sub_string(quote["speaker"], name_map)
            if isinstance(quote.get("context"), str):
                quote["context"] = _sub_string(quote["context"], name_map)

    for stat in out.get("speaker_stats") or []:
        if isinstance(stat, dict) and isinstance(stat.get("name"), str):
            stat["name"] = _sub_string(stat["name"], name_map)

    return out


def recompute_speaker_stats_from_journal(meeting_dir: Path) -> list[dict] | None:
    """Recompute ``speaker_stats`` from the live journal + speakers state.

    The LLM bakes ``speaker_stats`` into ``summary.json`` at generation
    time. Any subsequent diarization re-run, cluster merge, or operator
    rename will leave that array stale - the journal's
    ``speakers[].cluster_id`` entries will move on, but the summary
    keeps the old grouping. The 2026-05-26 test meeting hit this with
    two clusters in ``detected_speakers.json`` and three rows in
    ``summary.speaker_stats`` claiming a phantom "Speaker 3" with the
    bulk of the speaking time - caught by
    ``scripts/probe_meeting_speakers.py``.

    Returns ``None`` (callers should leave the existing array alone)
    when the journal is missing/empty; otherwise the freshly-computed
    list of speaker stats with the same shape the LLM emitted:
    ``{name, segments, speaking_seconds, pct}``.
    """
    journal_path = meeting_dir / "journal.jsonl"
    if not journal_path.exists():
        return None

    # Resolve cluster_id → friendly name via the *current* speakers
    # file so a post-meeting rename flows through. The journal's
    # ``speakers[].display_name`` is frozen at recording time; we
    # don't trust it.
    cluster_to_name: dict[object, str] = {}
    speakers_path = meeting_dir / "detected_speakers.json"
    if speakers_path.exists():
        try:
            for s in json.loads(speakers_path.read_text()):
                cid = s.get("cluster_id")
                if cid is None:
                    continue
                cluster_to_name[cid] = (
                    s.get("identity") or s.get("display_name") or f"Speaker {cid}"
                )
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning(
                "recompute_speaker_stats: failed to read %s: %s",
                speakers_path,
                exc,
            )

    stats: dict[str, dict] = {}
    try:
        raw = journal_path.read_text()
    except OSError as exc:
        logger.warning(
            "recompute_speaker_stats: failed to read %s: %s",
            journal_path,
            exc,
        )
        return None

    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        sp = event.get("speakers") or []
        if not sp:
            continue
        s0 = sp[0]
        cid = s0.get("cluster_id")
        # Live name wins over journal's frozen display_name so renames
        # propagate. Fall back to the journal's name if the cluster id
        # isn't in detected_speakers.json anymore (orphaned segments -
        # usually leftovers from a pre-consolidation diarization run).
        name = cluster_to_name.get(cid) or (
            s0.get("identity") or s0.get("display_name") or f"Speaker {cid}"
        )
        bucket = stats.setdefault(
            name,
            {"name": name, "segments": 0, "speaking_ms": 0},
        )
        bucket["segments"] += 1
        bucket["speaking_ms"] += max(0, (event.get("end_ms", 0) - event.get("start_ms", 0)))

    total_ms = sum(b["speaking_ms"] for b in stats.values())
    out: list[dict] = []
    for b in sorted(stats.values(), key=lambda x: -x["speaking_ms"]):
        out.append(
            {
                "name": b["name"],
                "segments": b["segments"],
                "speaking_seconds": round(b["speaking_ms"] / 1000),
                "pct": (round(b["speaking_ms"] / total_ms * 100, 1) if total_ms > 0 else 0),
            }
        )
    return out


def refresh_summary_stats(summary: dict, meeting_dir: Path) -> dict:
    """Replace stale ``speaker_stats`` + ``metadata.num_speakers`` with
    values recomputed from the live journal + speakers file.

    Mutates a copy of ``summary``; returns the updated dict. No-op when
    the journal can't be read (offline tests, malformed meetings) - in
    that case the frozen LLM-emitted values pass through unchanged.
    """
    fresh = recompute_speaker_stats_from_journal(meeting_dir)
    if fresh is None:
        return summary
    out = deepcopy(summary)
    out["speaker_stats"] = fresh
    meta = out.setdefault("metadata", {})
    if isinstance(meta, dict):
        meta["num_speakers"] = len(fresh)
    return out


def load_normalized_summary(meeting_dir: Path, lang: str | None = None) -> dict | None:
    """Read ``summary.json`` (or ``summary_{lang}.json`` when ``lang``
    is given and the translated cache exists), refresh stale counts
    from the live journal, and apply ``detected_speakers.json`` rename
    corrections in one shot. Returns ``None`` if the summary file is
    missing or malformed.

    Single source of truth for every summary reader (GET /summary,
    email export, meetings list preview). When ``lang`` is given but
    the translated cache hasn't been materialized yet, falls back to
    the default summary - the GET /summary endpoint is responsible
    for kicking off translation; readers like the email export
    should not block on a translation round-trip.
    """
    path: Path | None = None
    if lang:
        cached = meeting_dir / f"summary_{lang.lower()}.json"
        if cached.exists():
            path = cached
    if path is None:
        path = meeting_dir / "summary.json"
    if not path.exists():
        return None
    try:
        summary = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("load_normalized_summary: failed to read %s: %s", path, exc)
        return None
    summary = refresh_summary_stats(summary, meeting_dir)
    return apply_speaker_corrections(summary, build_name_map(meeting_dir))
