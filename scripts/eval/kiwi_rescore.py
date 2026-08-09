"""Offline COMET-Kiwi rescore for judge scorecards.

The in-process Kiwi pass inside judge_translation dies silently in the
app venv (its comet/transformers pins conflict with the app's
huggingface-hub), leaving summaries with cometkiwi coverage 0. This
script runs in the ISOLATED scoring venv instead: it re-reads the
journal the judge scored, runs Unbabel/wmt22-cometkiwi-da over every
(source, translation) pair, writes cometkiwi.jsonl next to the other
scorecard files, and patches the summary's cometkiwi block in place.

Deliberately app-free: the journal parsing here is the minimal subset
of the judge's loader (final segments with a translation), so the
scoring venv never needs meeting_scribe importable.

Usage:
  venv-scoring/bin/python scripts/eval/kiwi_rescore.py \
      --journal <journal.jsonl> --scorecard-dir eval-out/<id>/<tag>
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def load_pairs(journal: Path) -> list[dict]:
    """Latest revision per segment id, source + translation text."""
    latest: dict[str, dict] = {}
    for line in journal.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        seg = event.get("segment_id") or event.get("id")
        text = event.get("text") or ""
        translation = (event.get("translation") or {}).get("text") or ""
        if not seg or not text or not translation:
            continue
        rev = event.get("revision", 0)
        if seg not in latest or rev >= latest[seg].get("revision", 0):
            latest[seg] = {"segment_id": seg, "revision": rev, "src": text, "mt": translation}
    return sorted(latest.values(), key=lambda r: r["segment_id"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal", required=True, type=Path)
    parser.add_argument("--scorecard-dir", required=True, type=Path)
    parser.add_argument("--batch-size", type=int, default=16)
    args = parser.parse_args()

    pairs = load_pairs(args.journal)
    if not pairs:
        raise SystemExit("no scoreable (source, translation) pairs in journal")

    from comet import load_from_checkpoint
    from huggingface_hub import snapshot_download

    # comet's own registry rejects the kiwi name on some versions; the HF
    # snapshot + direct checkpoint load works on all of them (gated model:
    # needs HF_TOKEN with the license accepted).
    repo = snapshot_download("Unbabel/wmt22-cometkiwi-da")
    model = load_from_checkpoint(str(Path(repo) / "checkpoints" / "model.ckpt"))
    data = [{"src": p["src"], "mt": p["mt"]} for p in pairs]
    # gpus=0: the scoring venv runs on whatever box has CPU to spare; the
    # serving GPUs stay untouched.
    out = model.predict(data, batch_size=args.batch_size, gpus=0)

    scores = [float(s) for s in out["scores"]]
    kiwi_path = args.scorecard_dir / "cometkiwi.jsonl"
    with kiwi_path.open("w", encoding="utf-8") as fh:
        for pair, score in zip(pairs, scores, strict=True):
            fh.write(json.dumps({
                "segment_id": pair["segment_id"], "revision": pair["revision"],
                "score": round(score, 5),
            }, ensure_ascii=False) + "\n")

    mean = sum(scores) / len(scores)
    stdev = (sum((s - mean) ** 2 for s in scores) / len(scores)) ** 0.5
    summary_path = args.scorecard_dir / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    summary["cometkiwi"] = {
        "mean": round(mean, 5), "stdev": round(stdev, 5),
        "coverage": len(scores), "total": summary.get("cometkiwi", {}).get("total", len(scores)),
        "rescored_offline": True,
    }
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False))
    print(f"kiwi rescore: {len(scores)} segments, mean={mean:.4f} -> {summary_path}")


if __name__ == "__main__":
    main()
