#!/usr/bin/env python3
"""Diagnose why the glasses lens shows (or drops) transcript lines.

Given a meeting ``journal.jsonl`` (the exact events the view WS broadcasts to
the display sidecar), replays each line through the SAME filters the sidecar
applies and reports where lines die:

  1. ``event_qualifies`` (final + done translation + non-empty text)
  2. ``place_bilingual`` against the meeting language pair (the silent
     ``filtered_nonpair`` drop that the sidecar log does NOT surface)

Run:  meeting-scribe-python scripts/diag_lens_flow.py <journal.jsonl> [en ja]

Reusable: point it at any journal to see, on real data, whether the lens got
zero lines because nothing qualified, because the pair placement rejected them,
or because everything reached the wire (pointing at a device-render issue).
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sovereignsight_hub.models import (
    event_qualifies,
    place_bilingual,
    to_display_line,
)


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    path = Path(sys.argv[1])
    pair = (sys.argv[2], sys.argv[3]) if len(sys.argv) >= 4 else ("en", "ja")

    total = qualified = kept = 0
    langs: Counter[str] = Counter()
    tgts: Counter[str] = Counter()
    drop_reasons: Counter[str] = Counter()
    samples: list[str] = []

    for raw in path.read_text(errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        total += 1
        if not event_qualifies(obj):
            continue
        qualified += 1
        line = to_display_line(obj)
        langs[line.source_language or "<empty>"] += 1
        tgts[line.target_language or "<empty>"] += 1
        placed = place_bilingual(line, pair)
        if placed is None:
            src, tgt = line.source_language, line.target_language
            if src == tgt:
                drop_reasons["src==tgt"] += 1
            elif {src, tgt} != set(pair):
                drop_reasons[f"set{{{src},{tgt}}}!={set(pair)}"] += 1
            else:
                drop_reasons["other"] += 1
            if len(samples) < 8:
                samples.append(
                    f"  DROP src={src!r} tgt={tgt!r} "
                    f"orig={line.original[:40]!r} transl={line.translation[:40]!r}"
                )
        else:
            kept += 1

    print(f"journal: {path}")
    print(f"pair pinned to lens slots: {pair}")
    print(f"total journal lines:      {total}")
    print(f"event_qualifies (final+done+text): {qualified}")
    print(f"place_bilingual KEEPS (reach ch5): {kept}")
    print(f"place_bilingual DROPS (filtered_nonpair, INVISIBLE in sidecar log): {qualified - kept}")
    print(f"top-level language (source) counts: {dict(langs)}")
    print(f"translation.target_language counts: {dict(tgts)}")
    if drop_reasons:
        print(f"drop reasons: {dict(drop_reasons)}")
    if samples:
        print("sample drops:")
        print("\n".join(samples))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
