"""Surface the speaker-count disconnect between diarization, the
journal, and the LLM-generated summary for a given meeting.

Walks the four artefacts:

  * ``detected_speakers.json`` - clusters diarization found + any
    operator renames.
  * ``journal.jsonl`` - per-segment ``speakers[]`` entries. The
    summary prompt counts unique speaker NAMES (not cluster ids) so
    every distinct identity/display_name string adds to the count.
  * ``summary.json`` - ``metadata.num_speakers`` (post-LLM persisted)
    and ``speaker_stats[]``.
  * ``meta.json`` - for context.

Reports the count from each source side-by-side so the divergence is
obvious, and dumps a small table of cluster_id → name occurrences in
the journal so you can see WHY the count is what it is.

Usage:
  python3 scripts/probe_meeting_speakers.py <meeting_id>
  python3 scripts/probe_meeting_speakers.py            # newest meeting
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

MEETINGS_DIR = Path("meetings")


def _newest_meeting() -> str | None:
    if not MEETINGS_DIR.is_dir():
        return None
    candidates = [p for p in MEETINGS_DIR.iterdir() if p.is_dir()]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime).name


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        return {"_error": f"{type(exc).__name__}: {exc}"}


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out: list[dict] = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _summary_path(meeting_dir: Path) -> Path:
    """Return ``summary.json`` if present; the file may not exist if
    finalization didn't run a summary pass."""
    return meeting_dir / "summary.json"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "meeting_id",
        nargs="?",
        help="meeting id (uuid). Omit for the newest meeting on disk.",
    )
    args = ap.parse_args()

    mid = args.meeting_id or _newest_meeting()
    if not mid:
        print("no meetings found under meetings/", file=sys.stderr)
        return 2
    meeting_dir = MEETINGS_DIR / mid
    if not meeting_dir.is_dir():
        print(f"no such meeting dir: {meeting_dir}", file=sys.stderr)
        return 2

    print(f"== meeting {mid} ==")

    speakers = _read_json(meeting_dir / "detected_speakers.json")
    if isinstance(speakers, list):
        print(f"\ndetected_speakers.json ({len(speakers)} clusters):")
        for s in speakers:
            print(
                f"  cluster_id={s.get('cluster_id')!r}  "
                f"display_name={s.get('display_name')!r}  "
                f"identity={s.get('identity')!r}"
            )
    else:
        print(f"\ndetected_speakers.json: {speakers}")

    events = _read_jsonl(meeting_dir / "journal.jsonl")
    print(f"\njournal.jsonl: {len(events)} events")

    by_cluster: Counter[object] = Counter()
    by_name: Counter[str] = Counter()
    for e in events:
        sp = e.get("speakers") or []
        if not sp:
            continue
        s0 = sp[0]
        cid = s0.get("cluster_id")
        name = s0.get("identity") or s0.get("display_name") or f"Speaker {cid}"
        by_cluster[cid] += 1
        by_name[name] += 1

    print(f"\nunique cluster_ids in journal: {len(by_cluster)}")
    for cid, n in by_cluster.most_common():
        print(f"  cluster_id={cid!r}: {n} events")
    print(f"\nunique NAMES in journal (this is what the summary prompt counts): {len(by_name)}")
    for name, n in by_name.most_common():
        print(f"  {name!r}: {n} events")

    summary = _read_json(_summary_path(meeting_dir))
    if isinstance(summary, dict) and "_error" not in summary:
        meta = summary.get("metadata") or {}
        stats = summary.get("speaker_stats") or []
        print(f"\nsummary.json metadata.num_speakers={meta.get('num_speakers')!r}")
        print(f"summary.json speaker_stats: {len(stats)} entries")
        for s in stats:
            print(
                f"  name={s.get('name')!r}  "
                f"segments={s.get('segments')}  "
                f"speaking_s={s.get('speaking_seconds')}"
            )
        executive = summary.get("executive_summary") or ""
        if executive:
            print("\nexecutive_summary (first 240 chars):")
            print(f"  {executive[:240]}")
    else:
        print(f"\nsummary.json: {summary}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
