#!/usr/bin/env python3
"""Regression diff for the live-baseline regression corpus.

Compares a freshly-reprocessed meeting's ``journal.jsonl`` against a
locked baseline + its annotations.  Reports pass/fail against the
invariants in ``known_issues.json`` and surfaces any new failures
not present in the baseline.

Usage:
    python scripts/bench/regression_diff.py \\
        --baseline benchmarks/regression/<corpus>/journal.jsonl \\
        --current <repo-root>/meetings/<id>/journal.jsonl
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# Match the W1 romaji-Japanese flagger's pattern set (per
# src/meeting_scribe/backends/asr_filters.py:_looks_like_romaji_japanese
# on dev tip). We don't import it because primary may not have W1 yet;
# this harness must run on any build.
_JA_FILLER_LOOP = re.compile(r"(でで|それそれ|うんうん|ななな|ばば){2,}|([あ-んア-ン])\2{3,}")
_ZH_FILLER_LOOP = re.compile(r"[嘎啦哎呀]{2,}|[ガナバ]{4,}")

# Lightweight romaji-Japanese signature (mirrors Phase 1's detector
# without importing it). For audit purposes only.
_ROMAJI_HONORIFIC = re.compile(r"\b\w+-(san|kun|chan|sama)\b", re.I)
_ROMAJI_STRONG_RE = re.compile(
    r"\b(san|desu|mashita|kudasai|arigatou?|sumimasen|kanji|hiragana|katakana|watashi|anata|sensei)\b",
    re.I,
)


def load_journal(path: Path) -> list[dict]:
    out: list[dict] = []
    if not path.exists():
        sys.exit(f"journal not found: {path}")
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except Exception:
            continue
        if "segment_id" not in e:
            continue
        out.append(e)
    return out


def dedup_keep_last(events: list[dict]) -> dict[str, dict]:
    """Journal.jsonl appends revisions; keep the highest-revision entry per segment."""
    by_id: dict[str, dict] = {}
    for e in events:
        sid = e["segment_id"]
        prev = by_id.get(sid)
        if prev is None or e.get("revision", 0) >= prev.get("revision", 0):
            by_id[sid] = e
    return by_id


def count_filler_loops(by_id: dict[str, dict]) -> tuple[int, int]:
    ja_loops = 0
    zh_loops = 0
    for e in by_id.values():
        t = e.get("text", "") or ""
        if _JA_FILLER_LOOP.search(t):
            ja_loops += 1
        if _ZH_FILLER_LOOP.search(t):
            zh_loops += 1
    return ja_loops, zh_loops


def count_romaji_suspects(by_id: dict[str, dict]) -> int:
    n = 0
    for e in by_id.values():
        if e.get("language") != "en":
            continue
        t = e.get("text", "") or ""
        if _ROMAJI_HONORIFIC.search(t) or _ROMAJI_STRONG_RE.search(t):
            n += 1
    return n


def language_distribution(by_id: dict[str, dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for e in by_id.values():
        out[e.get("language", "?")] = out.get(e.get("language", "?"), 0) + 1
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--baseline", type=Path, required=True, help="baseline journal.jsonl")
    p.add_argument("--current", type=Path, required=True, help="current journal.jsonl")
    p.add_argument(
        "--annotations",
        type=Path,
        help="known_issues.json (defaults to <baseline-dir>/annotations/known_issues.json)",
    )
    args = p.parse_args(argv)

    ann_path = args.annotations or (args.baseline.parent / "annotations" / "known_issues.json")
    annotations = json.loads(ann_path.read_text()) if ann_path.exists() else {}

    base_events = load_journal(args.baseline)
    curr_events = load_journal(args.current)
    base = dedup_keep_last(base_events)
    curr = dedup_keep_last(curr_events)

    base_starts = {e["start_ms"]: e for e in base.values()}
    curr_starts = {e["start_ms"]: e for e in curr.values()}
    matching = set(base_starts) & set(curr_starts)
    only_base = set(base_starts) - matching
    only_curr = set(curr_starts) - matching

    same = diff = lang_diff = 0
    for st in matching:
        eb, ec = base_starts[st], curr_starts[st]
        if eb.get("text", "") == ec.get("text", "") and eb.get("language", "?") == ec.get(
            "language", "?"
        ):
            same += 1
        else:
            diff += 1
            if eb.get("language", "?") != ec.get("language", "?"):
                lang_diff += 1

    base_ja_loops, base_zh_loops = count_filler_loops(base)
    curr_ja_loops, curr_zh_loops = count_filler_loops(curr)
    base_romaji = count_romaji_suspects(base)
    curr_romaji = count_romaji_suspects(curr)
    base_langs = language_distribution(base)
    curr_langs = language_distribution(curr)

    failures: list[str] = []

    # INV-1 / INV-2: filler-loop counts must not increase.
    if curr_ja_loops > base_ja_loops:
        failures.append(f"INV-1 JA filler-loops increased: {base_ja_loops} → {curr_ja_loops}")
    if curr_zh_loops > base_zh_loops:
        failures.append(f"INV-2 ZH filler-loops increased: {base_zh_loops} → {curr_zh_loops}")
    # INV-3: romaji-suspect-en count must not increase.
    if curr_romaji > base_romaji:
        failures.append(
            f"INV-3 romaji-suspect EN segments increased: {base_romaji} → {curr_romaji}"
        )
    # INV-4: segment count delta within ±5%.
    base_n = len(base)
    curr_n = len(curr)
    if base_n > 0:
        pct = abs(curr_n - base_n) / base_n
        if pct > 0.05:
            failures.append(
                f"INV-4 segment-count delta {pct * 100:.1f}% exceeds ±5% ({base_n} → {curr_n})"
            )

    print(f"baseline: {args.baseline}")
    print(f"current:  {args.current}")
    print(f"annotations: {ann_path if ann_path.exists() else '(none)'}")
    print()
    print("--- segment overlap ---")
    print(f"  baseline segs: {len(base)}")
    print(f"  current segs:  {len(curr)}")
    print(
        f"  matching start_ms: {len(matching)}   only-base: {len(only_base)}   only-curr: {len(only_curr)}"
    )
    print(f"  identical text+lang: {same}   text-diff: {diff}   lang-diff: {lang_diff}")
    print()
    print("--- invariants ---")
    print(f"  JA filler-loops:        baseline={base_ja_loops}  current={curr_ja_loops}")
    print(f"  ZH filler-loops:        baseline={base_zh_loops}  current={curr_zh_loops}")
    print(f"  romaji-suspect EN:      baseline={base_romaji}  current={curr_romaji}")
    print(f"  segment-count delta:    {(curr_n - base_n) / max(base_n, 1) * 100:+.1f}%")
    print()
    print("--- language distribution ---")
    all_langs = sorted(set(base_langs) | set(curr_langs))
    for lg in all_langs:
        print(f"  {lg}: {base_langs.get(lg, 0)} → {curr_langs.get(lg, 0)}")
    print()
    print("--- known-issue tracking ---")
    for ki in annotations.get("known_issues", []):
        sid = ki["segment_id"]
        b = next((e for e in base.values() if e["segment_id"] == sid), None)
        # Match by start_ms, since reprocess regenerates segment_ids.
        st = b["start_ms"] if b else ki.get("start_ms")
        c = curr_starts.get(st)
        b_lang = b.get("language", "?") if b else "(absent)"
        c_lang = c.get("language", "?") if c else "(absent)"
        expected = ki.get("expected_language", "?")
        verdict = (
            "FIXED ✓"
            if c and c_lang == expected
            else "still broken (matches baseline)"
            if c and c_lang == b_lang
            else f"unexpected: {c_lang}"
        )
        print(f"  {ki['id']} @ start={st}ms: {ki['observed_text'][:50]!r}")
        print(
            f"      baseline lang={b_lang}  current lang={c_lang}  expected={expected}  → {verdict}"
        )
    print()
    if failures:
        print("--- FAILURES ---")
        for f in failures:
            print(f"  ✗ {f}")
        print()
        print("REGRESSION DETECTED")
        return 1
    print("OK: invariants hold")
    return 0


if __name__ == "__main__":
    sys.exit(main())
