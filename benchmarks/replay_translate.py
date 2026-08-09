#!/usr/bin/env python3
"""Re-translate a captured meeting's journal through an arbitrary endpoint.

Reads the (source_text, source_lang, target_lang) of every translated
segment out of a meeting's ``journal.jsonl`` (via
``scripts/eval/judge_segments.load_journal_segments`` - the same loader
``scripts/eval/judge_translation.py`` uses), re-translates each one
through ``--url`` using the exact production request payload
(``meeting_scribe.backends.translate_vllm.build_payload`` - temperature
0.3, max_tokens 256, ``enable_thinking=False``, ``stream=False``), and
writes a candidate ``journal.jsonl`` that ``judge_translation.py score``
can consume directly (same event shape: ``segment_id``, ``revision``,
``text``, ``language``, ``start_ms``/``end_ms``, ``translation.text`` /
``translation.target_language``).

This is the tool for "did model/endpoint X translate this real meeting
as well as production did" - point ``--url`` at a candidate vLLM
instance, then run ``judge_translation.py score`` on the output and
``compare --parity`` against a baseline scorecard of the original
journal.

Usage::

    python benchmarks/replay_translate.py \\
        --journal meetings/<id>/journal.jsonl \\
        --out eval-out/<id>/candidate/journal.jsonl \\
        --url http://candidate-vllm:8000
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "eval"))
from judge_segments import Segment, load_journal_segments

from meeting_scribe.backends.translate_vllm import build_payload
from meeting_scribe.languages import get_translation_prompt

# Experimental prompt addendum for the 4B parity candidate: the live
# two-shot prompt was tuned on the 35B; small models flub FRAGMENT
# segments (the measured regression tail), so this variant adds an
# explicit fragment instruction plus fragment exemplars. Lives here,
# not in languages.py, until it wins its A/B.
_FRAGMENT_ADDENDUM = {
    ("ja", "en"): (
        "\nIf the input is a sentence fragment (trailing particle, dropped"
        " subject, mid-thought cut), translate it as a fragment continuing"
        " the conversation. Never expand a fragment into an invented full"
        " sentence.\nMore examples:\n"
        "で、その件なんですけど -> So, about that matter,\n"
        "予算がちょっと… -> The budget is a bit...\n"
        "お願いできればと。 -> If you could, please.\n"
    ),
    ("en", "ja"): (
        "\nIf the input is a sentence fragment, translate it as a fragment"
        " continuing the conversation. Never expand a fragment into an"
        " invented full sentence.\nMore examples:\n"
        "And the other thing is -> それからもう一つは\n"
        "which we haven't tested yet. -> まだテストしていない部分ですが。\n"
        "So yeah. -> ということです。\n"
    ),
}


def _resolve_model(client: httpx.Client, url: str, model: str) -> str:
    if model and model != "auto":
        return model
    try:
        resp = client.get(f"{url}/v1/models")
        resp.raise_for_status()
        return resp.json()["data"][0]["id"]
    except Exception:
        return "default"


def _translate_segment(
    client: httpx.Client,
    url: str,
    model_id: str,
    seg: Segment,
    seed: int,
    prior_context: list[tuple[str, str]] | None = None,
    fragment_prompt: bool = False,
    temperature: float | None = None,
) -> tuple[str, float]:
    """Translate one segment through the production payload path; return
    (translated_text, elapsed_ms). Errors surface as ``ERROR: <reason>``
    so one bad segment doesn't abort the whole replay. ``prior_context``
    mirrors the live path's rolling (source, translation) history so a
    context-window experiment replays exactly what production would send."""
    system_prompt = get_translation_prompt(
        seg.source_lang, seg.target_lang, prior_context=prior_context or None
    )
    if fragment_prompt:
        system_prompt += _FRAGMENT_ADDENDUM.get((seg.source_lang, seg.target_lang), "")
    if temperature is None:
        payload = build_payload(model_id, system_prompt, seg.source_text, seed=seed)
    else:
        payload = build_payload(
            model_id, system_prompt, seg.source_text, seed=seed, temperature=temperature
        )
    t0 = time.monotonic()
    try:
        resp = client.post(f"{url}/v1/chat/completions", json=payload)
        resp.raise_for_status()
        translated = resp.json()["choices"][0]["message"]["content"].strip()
    except Exception as exc:
        translated = f"ERROR: {exc}"
    return translated, (time.monotonic() - t0) * 1000


def _stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"count": 0, "mean": 0.0, "p50": 0.0, "p95": 0.0, "max": 0.0}
    s = sorted(values)
    n = len(s)
    return {
        "count": n,
        "mean": round(statistics.fmean(s), 1),
        "p50": round(s[int(n * 0.50)], 1),
        "p95": round(s[min(n - 1, int(n * 0.95))], 1),
        "max": round(s[-1], 1),
    }


def replay(
    journal_path: Path,
    out_path: Path,
    url: str,
    model: str,
    seed: int,
    limit: int | None,
    context_window: int = 0,
    fragment_prompt: bool = False,
    temperature: float | None = None,
    context_directions: set[tuple[str, str]] | None = None,
) -> None:
    segments = load_journal_segments(journal_path)
    if limit is not None:
        segments = segments[:limit]
    if not segments:
        print("error: no translatable segments in journal", file=sys.stderr)
        raise SystemExit(1)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    latencies: list[float] = []
    # Rolling (source, translation) history per direction, mirroring the
    # live path's per-direction window: mixing directions would leak
    # target-language text into the wrong prompt.
    history: dict[tuple[str, str], list[tuple[str, str]]] = {}

    with httpx.Client(timeout=60.0) as client:
        model_id = _resolve_model(client, url, model)
        print(
            f"Replaying {len(segments)} segments via {url} "
            f"(model={model_id}, context_window={context_window}) -> {out_path}"
        )

        with out_path.open("w", encoding="utf-8") as fout:
            for i, seg in enumerate(segments):
                direction = (seg.source_lang, seg.target_lang)
                use_ctx = context_window and (
                    context_directions is None or direction in context_directions
                )
                prior = history.get(direction, [])[-context_window:] if use_ctx else None
                translated, elapsed_ms = _translate_segment(
                    client, url, model_id, seg, seed + i, prior_context=prior,
                    fragment_prompt=fragment_prompt, temperature=temperature,
                )
                if context_window and not translated.startswith("ERROR:"):
                    history.setdefault(direction, []).append((seg.source_text, translated))
                latencies.append(elapsed_ms)
                event = {
                    "segment_id": seg.segment_id,
                    "revision": 0,
                    "is_final": True,
                    "start_ms": i * 1000,
                    "end_ms": i * 1000 + 999,
                    "language": seg.source_lang,
                    "text": seg.source_text,
                    "translation": {
                        "status": "done",
                        "text": translated,
                        "target_language": seg.target_lang,
                    },
                }
                fout.write(json.dumps(event, ensure_ascii=False) + "\n")
                if (i + 1) % 20 == 0:
                    print(f"  replayed {i + 1}/{len(segments)}")

    sidecar = Path(str(out_path) + ".stats.json")
    sidecar.write_text(json.dumps(_stats(latencies), ensure_ascii=False, indent=2))
    print(f"Wrote {out_path} ({len(segments)} segments)")
    print(f"Wrote {sidecar}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--journal", required=True, help="path to the source meeting's journal.jsonl")
    parser.add_argument("--out", required=True, help="output path for the candidate journal.jsonl")
    parser.add_argument("--url", required=True, help="candidate translation endpoint (vLLM OpenAI-compat)")
    parser.add_argument("--model", default="auto", help="model id, or 'auto' to detect via GET /v1/models")
    parser.add_argument("--seed", type=int, default=1234, help="base seed; segment i uses seed + i")
    parser.add_argument("--limit", type=int, default=None, help="only replay the first N segments")
    parser.add_argument(
        "--context-window", type=int, default=0,
        help="rolling prior-segment context per direction (mirrors "
        "live_translate_context_window; 0 = stateless like today's live path)",
    )
    parser.add_argument(
        "--fragment-prompt", action="store_true",
        help="append the experimental fragment instruction + exemplars",
    )
    parser.add_argument(
        "--context-directions", default=None,
        help="comma list like 'ja:en' restricting which directions get "
        "context (mirrors live_translate_context_directions; default all)",
    )
    parser.add_argument(
        "--temperature", type=float, default=None,
        help="override the live payload temperature (default: keep 0.3)",
    )
    args = parser.parse_args()

    directions = None
    if args.context_directions:
        directions = {
            tuple(pair.split(":", 1)) for pair in args.context_directions.split(",")
        }
    replay(
        Path(args.journal), Path(args.out), args.url, args.model, args.seed,
        args.limit, context_window=args.context_window,
        fragment_prompt=args.fragment_prompt, temperature=args.temperature,
        context_directions=directions,
    )


if __name__ == "__main__":
    main()
