"""Gemini cross-validation of the local ASR + translation stack.

We already hand-labelled gold references for one meeting (hand-corrected ASR
transcripts and a human interpreter's Japanese). This harness scores a second,
independent system, Google's Gemini, against the SAME gold windows, so the
output is Local vs Gemini vs human ground truth rather than "do we agree with
Gemini". It reuses the eval-suite scoring layer wholesale; the only new work is
slicing each gold window's audio, sending it to Gemini, and shaping the reply
into the event dicts the scorers already understand.

Three comparisons (select with --mode):
  asr  - audio slice  -> transcript, WER/CER vs reference_text (19 gold windows)
  mt   - source_en text -> Japanese, BLEU/COMET vs reference_ja (3 windows)
  e2e  - audio slice  -> Japanese directly (Gemini one-shot, bonus column)

Privacy: every output carries verbatim meeting content, so it is written
OFF-repo only (under $SDDC_EVAL_RESULTS). A hard guard refuses to run if that
path resolves inside the repo worktree. Local MT uses the vLLM backend with its
shared autosre logging suppressed so no gold text leaks to that sink.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

# Put the repo root on the path so the `benchmarks` namespace imports when this
# file is run as a script (the CLI delegate invokes it via sys.executable). This
# module is benchmarks/eval_suite/, so the repo root is parents[2].
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from benchmarks.eval_suite import artifact_io as io
from benchmarks.eval_suite import live_replay, metrics_ref
from benchmarks.eval_suite.gemini_client import GeminiClient, GeminiError

DEFAULT_MEETING = "43baf082-f724-4c78-bf25-5b9b4e7ae0af"
DEFAULT_MODEL = "gemini-3.5-flash"
DEFAULT_CORPUS = Path("/data/meeting-scribe/meetings")
TRANSLATE_URL = "http://10.96.0.30:8010"
ASR_URL = "http://10.96.0.23:8003"
_FREE_TIER_RPM = 9  # stay under the 10 req/min free-tier ceiling


class PreflightError(RuntimeError):
    """A prerequisite failed before any external call was made."""


# --- gold reference loading -------------------------------------------------


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]


def load_wer_windows(meeting_id: str) -> list[dict[str, Any]]:
    path = io.refs_root() / f"wer_{meeting_id}.jsonl"
    if not path.exists():
        raise PreflightError(f"missing ASR gold refs: {path}")
    return _load_jsonl(path)


def load_interp_windows(meeting_id: str) -> list[dict[str, Any]]:
    path = io.refs_root() / f"interp_{meeting_id}.jsonl"
    if not path.exists():
        raise PreflightError(f"missing interpreter gold refs: {path}")
    return _load_jsonl(path)


# --- event shaping (must match what each scorer reads) ----------------------


def _asr_event(window: dict[str, Any], text: str) -> dict[str, Any]:
    """ASR scorer reads a flat ``text`` field via align_to_windows(field='text')."""
    return {"start_ms": int(window["start_ms"]), "end_ms": int(window["end_ms"]), "text": text}


def _mt_event(window: dict[str, Any], ja_text: str) -> dict[str, Any]:
    """MT scorer reads ``ev['translation']['text']`` (field='translation_text')."""
    return {
        "start_ms": int(window["start_ms"]),
        "end_ms": int(window["end_ms"]),
        "translation": {"status": "done", "text": ja_text, "target_language": "ja"},
    }


# --- audio slicing ----------------------------------------------------------


def _slice_wav_b64(pcm: bytes, window: dict[str, Any]) -> str:
    """Cut the [start_ms,end_ms] slice from full-meeting PCM and WAV+b64 it."""
    from meeting_scribe.asr_request import encode_pcm16_to_wav_b64

    clip, _ = live_replay._slice_pcm(pcm, (int(window["start_ms"]), int(window["end_ms"])), None)
    return encode_pcm16_to_wav_b64(clip)


# --- off-repo write guard ---------------------------------------------------


def assert_off_repo() -> Path:
    """Refuse to run if results would land inside the repo worktree."""
    root = io.results_root()
    if io.is_under_repo(root):
        raise PreflightError(
            f"results_root {root} is under the repo worktree. gemini-xref writes "
            "verbatim meeting content; set SDDC_EVAL_RESULTS off-repo "
            "(default /data/meeting-scribe/eval-results)."
        )
    return root


# --- preflight --------------------------------------------------------------


def preflight(
    meeting_id: str,
    corpus_dir: Path,
    mode: str,
    *,
    need_key: bool,
    skip_local_mt: bool,
    rerun_local_asr: bool,
    translate_url: str = TRANSLATE_URL,
) -> dict[str, Any]:
    """Validate everything that can fail before the first Gemini call."""
    assert_off_repo()

    wer = load_wer_windows(meeting_id) if mode in ("asr", "all") else []
    interp = load_interp_windows(meeting_id) if mode in ("mt", "e2e", "all") else []

    pcm_path = corpus_dir / meeting_id / "audio" / "recording.pcm"
    needs_audio = bool(wer) or mode in ("e2e", "all")
    if needs_audio:
        if not pcm_path.exists():
            raise PreflightError(f"missing audio: {pcm_path}")
        if not os.access(pcm_path, os.R_OK):
            raise PreflightError(
                f"audio not readable by this user: {pcm_path} (run as the data "
                "owner, e.g. delladmin)"
            )

    if need_key and not (os.environ.get("GEMINI_API_KEY") or "").strip():
        raise PreflightError("GEMINI_API_KEY not set")

    local_mt = (mode in ("mt", "all")) and not skip_local_mt
    if local_mt and need_key:
        _probe_local_translate(translate_url)

    gemini_calls = len(wer) + (len(interp) if mode in ("mt", "all") else 0)
    gemini_calls += len(interp) if mode in ("e2e", "all") else 0

    return {
        "wer": wer,
        "interp": interp,
        "pcm_path": pcm_path,
        "needs_audio": needs_audio,
        "local_mt": local_mt,
        "rerun_local_asr": rerun_local_asr,
        "translate_url": translate_url,
        "gemini_calls": gemini_calls,
    }


def _probe_local_translate(url: str = TRANSLATE_URL) -> None:
    import httpx

    if os.environ.get("SCRIBE_INSTANCE") != "dev":
        raise PreflightError(
            "SCRIBE_INSTANCE!=dev while local MT is enabled: local GPU work would "
            "run at prod priority. Launch via the CLI delegate or set it, or pass "
            "--skip-local-mt."
        )
    try:
        resp = httpx.get(f"{url}/v1/models", timeout=5.0)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise PreflightError(
            f"local translate endpoint {url} unreachable ({exc}). Start "
            "it or pass --skip-local-mt to compare Gemini against gold only."
        ) from exc


# --- pacing -----------------------------------------------------------------


class _Pacer:
    """Keep outbound Gemini calls under the free-tier requests-per-minute cap."""

    def __init__(self, rpm: int = _FREE_TIER_RPM) -> None:
        self._min_interval = 60.0 / max(rpm, 1)
        self._last = 0.0

    async def wait(self) -> None:
        now = time.monotonic()
        gap = now - self._last
        if gap < self._min_interval:
            await asyncio.sleep(self._min_interval - gap)
        self._last = time.monotonic()


# --- comparison stages ------------------------------------------------------


async def _run_asr(
    client: GeminiClient, pcm: bytes, windows: list[dict[str, Any]], pacer: _Pacer
) -> dict[str, Any]:
    gemini_events, local_events, scored, detail, errors = [], [], [], [], []
    for w in windows:
        wav_b64 = _slice_wav_b64(pcm, w)
        await pacer.wait()
        try:
            g_text = await client.transcribe(wav_b64)
        except GeminiError as exc:
            # Drop this window (e.g. a per-day quota boundary on the last call)
            # rather than losing every window scored so far.
            errors.append({"start_ms": int(w["start_ms"]), "error": str(exc)[:300]})
            continue
        l_text = w.get("asr_text", "") or ""
        gemini_events.append(_asr_event(w, g_text))
        local_events.append(_asr_event(w, l_text))
        scored.append(w)
        detail.append(
            {
                "start_ms": int(w["start_ms"]),
                "end_ms": int(w["end_ms"]),
                "reference_text": w.get("reference_text", ""),
                "local_text": l_text,
                "gemini_text": g_text,
            }
        )
    return {
        "n_windows": len(scored),
        "n_errors": len(errors),
        "errors": errors,
        "local": metrics_ref.score_asr_against_slice(local_events, scored),
        "gemini": metrics_ref.score_asr_against_slice(gemini_events, scored),
        "windows": detail,
    }


async def _run_mt(
    client: GeminiClient,
    windows: list[dict[str, Any]],
    pacer: _Pacer,
    *,
    with_comet: bool,
    local_mt: bool,
    translate_url: str = TRANSLATE_URL,
) -> dict[str, Any]:
    gemini_events, local_events, scored, detail, errors = [], [], [], [], []
    local_translations = await _local_translate(windows, translate_url) if local_mt else {}
    for w in windows:
        await pacer.wait()
        try:
            g_ja = await client.translate_text(w.get("source_en", ""), source="en", target="ja")
        except GeminiError as exc:
            errors.append({"start_ms": int(w["start_ms"]), "error": str(exc)[:300]})
            continue
        gemini_events.append(_mt_event(w, g_ja))
        scored.append(w)
        row = {
            "start_ms": int(w["start_ms"]),
            "end_ms": int(w["end_ms"]),
            "source_en": w.get("source_en", ""),
            "reference_ja": w.get("reference_ja", ""),
            "gemini_ja": g_ja,
        }
        l_ja = local_translations.get(int(w["start_ms"]))
        if l_ja is not None:
            local_events.append(_mt_event(w, l_ja))
            row["local_ja"] = l_ja
        detail.append(row)
    out = {
        "n_windows": len(scored),
        "n_errors": len(errors),
        "errors": errors,
        "gemini": metrics_ref.score_mt_against_interpreter(
            gemini_events, scored, with_comet=with_comet
        ),
        "windows": detail,
    }
    if local_events:
        out["local"] = metrics_ref.score_mt_against_interpreter(
            local_events, scored, with_comet=with_comet
        )
    else:
        out["local"] = {"skipped": "local MT unavailable"}
    return out


async def _local_translate(
    windows: list[dict[str, Any]], translate_url: str = TRANSLATE_URL
) -> dict[int, str]:
    """Re-translate each source_en with the local vLLM backend (no autosre log).

    Admission refusals (a live prod meeting holding the GPU) drop that window's
    local column rather than force-taking the lease.
    """
    from meeting_scribe.backends.translate_vllm import VllmTranslateBackend
    from meeting_scribe.runtime.gpu_admission import AdmissionRefused, PreemptedByProd

    backend = VllmTranslateBackend(base_url=translate_url, temperature=0.0, log_translations=False)
    out: dict[int, str] = {}
    await backend.start()
    try:
        for w in windows:
            try:
                out[int(w["start_ms"])] = await backend.translate(
                    w.get("source_en", ""), "en", "ja"
                )
            except (AdmissionRefused, PreemptedByProd) as exc:
                print(f"  local MT skipped for window {w['start_ms']}: {exc}", file=sys.stderr)
    finally:
        await backend.stop()
    return out


async def _run_e2e(
    client: GeminiClient, pcm: bytes, windows: list[dict[str, Any]], pacer: _Pacer
) -> dict[str, Any]:
    events, scored, detail, errors = [], [], [], []
    for w in windows:
        wav_b64 = _slice_wav_b64(pcm, w)
        await pacer.wait()
        try:
            g_ja = await client.speech_to_translation(wav_b64, source="en", target="ja")
        except GeminiError as exc:
            errors.append({"start_ms": int(w["start_ms"]), "error": str(exc)[:300]})
            continue
        events.append(_mt_event(w, g_ja))
        scored.append(w)
        detail.append(
            {
                "start_ms": int(w["start_ms"]),
                "end_ms": int(w["end_ms"]),
                "reference_ja": w.get("reference_ja", ""),
                "gemini_ja": g_ja,
            }
        )
    return {
        "n_windows": len(scored),
        "n_errors": len(errors),
        "errors": errors,
        "gemini": metrics_ref.score_mt_against_interpreter(events, scored, with_comet=False),
        "windows": detail,
    }


# --- orchestration ----------------------------------------------------------


async def run(ctx: dict[str, Any], model: str, mode: str, *, with_comet: bool) -> dict[str, Any]:
    pcm = live_replay._read_raw_pcm16(ctx["pcm_path"]) if ctx["needs_audio"] else b""
    pacer = _Pacer()
    result: dict[str, Any] = {}
    translate_url = ctx.get("translate_url", TRANSLATE_URL)
    async with GeminiClient(model=model) as client:
        if mode in ("asr", "all") and ctx["wer"]:
            result["asr"] = await _run_asr(client, pcm, ctx["wer"], pacer)
        if mode in ("mt", "all") and ctx["interp"]:
            result["mt"] = await _run_mt(
                client,
                ctx["interp"],
                pacer,
                with_comet=with_comet,
                local_mt=ctx["local_mt"],
                translate_url=translate_url,
            )
        if mode in ("e2e", "all") and ctx["interp"]:
            result["e2e"] = await _run_e2e(client, pcm, ctx["interp"], pacer)
    return result


# --- reporting (aggregate only, no verbatim text) ---------------------------


def _strip_windows(result: dict[str, Any]) -> dict[str, Any]:
    """Aggregate-only view of a result for the human report (drops text rows)."""
    out: dict[str, Any] = {}
    for stage, data in result.items():
        out[stage] = {k: v for k, v in data.items() if k != "windows"}
    return out


def build_report(comparison: dict[str, Any]) -> str:
    lines = [
        "# Gemini cross-validation",
        "",
        f"- meeting: `{comparison['meeting']}`",
        f"- model: `{comparison['model']}`",
        f"- generated: {comparison['generated_at']}",
        f"- gemini calls: {comparison['gemini_calls']}",
        "",
    ]
    res = comparison["results"]
    if "asr" in res:
        a = res["asr"]
        lines += [
            "## ASR (WER / CER vs hand-corrected gold)",
            f"- windows: {a['n_windows']}",
            f"- local:  WER {a['local'].get('wer')}  CER {a['local'].get('cer')}",
            f"- gemini: WER {a['gemini'].get('wer')}  CER {a['gemini'].get('cer')}",
            "",
        ]
    for stage, title in (("mt", "MT (source_en -> JA)"), ("e2e", "End-to-end speech -> JA")):
        if stage not in res:
            continue
        s = res[stage]
        local = s.get("local", {})
        lines += [
            f"## {title} (BLEU / COMET vs interpreter gold)",
            f"- windows: {s['n_windows']}",
        ]
        if "skipped" not in local:
            lines.append(
                f"- local:  BLEU {local.get('bleu', {}).get('bleu')}  "
                f"COMET {local.get('comet', {}).get('comet')}"
            )
        lines.append(
            f"- gemini: BLEU {s['gemini'].get('bleu', {}).get('bleu')}  "
            f"COMET {s['gemini'].get('comet', {}).get('comet')}"
        )
        lines.append("")
    return "\n".join(lines)


def _key_fingerprint() -> str:
    key = (os.environ.get("GEMINI_API_KEY") or "").encode()
    return hashlib.sha256(key).hexdigest()[:12] if key else ""


def write_outputs(comparison: dict[str, Any], ts: str) -> Path:
    out_dir = assert_off_repo() / f"gemini_xref_{ts}"
    io.write_json(out_dir / "comparison.json", comparison)
    io.write_text(out_dir / "report.md", build_report(comparison))
    return out_dir


# --- CLI --------------------------------------------------------------------


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Gemini cross-validation of local ASR + MT")
    p.add_argument("--meeting-id", default=DEFAULT_MEETING)
    p.add_argument("--corpus-dir", type=Path, default=DEFAULT_CORPUS)
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument(
        "--translate-url",
        default=TRANSLATE_URL,
        help="local translate vLLM endpoint (k3s ClusterIP by default)",
    )
    p.add_argument("--mode", choices=("asr", "mt", "e2e", "all"), default="all")
    p.add_argument("--allow-gemini-upload", action="store_true")
    p.add_argument("--with-comet", action="store_true")
    p.add_argument("--rerun-local-asr", action="store_true")
    p.add_argument("--skip-local-mt", action="store_true")
    p.add_argument("--max-windows", type=int, default=0)
    p.add_argument("--timestamp", default="")
    p.add_argument("--dry-run", action="store_true")
    return p.parse_args(argv)


def _consent_given(args: argparse.Namespace) -> bool:
    return args.allow_gemini_upload or os.environ.get("GEMINI_XREF_ALLOW_UPLOAD") == "1"


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    ts = args.timestamp or time.strftime("%Y%m%dT%H%M%S")

    if not args.dry_run and not _consent_given(args):
        print(
            "Refusing to upload meeting audio/text to Gemini without consent.\n"
            f"Model {args.model} runs on a free tier that may TRAIN on inputs. "
            "Re-run with --allow-gemini-upload (or GEMINI_XREF_ALLOW_UPLOAD=1) to "
            "proceed, or use --dry-run to inspect the plan.",
            file=sys.stderr,
        )
        return 2

    try:
        ctx = preflight(
            args.meeting_id,
            args.corpus_dir,
            args.mode,
            need_key=not args.dry_run,
            skip_local_mt=args.skip_local_mt,
            rerun_local_asr=args.rerun_local_asr,
            translate_url=args.translate_url,
        )
    except PreflightError as exc:
        print(f"preflight failed: {exc}", file=sys.stderr)
        return 2

    if args.max_windows > 0:
        ctx["wer"] = ctx["wer"][: args.max_windows]
        ctx["interp"] = ctx["interp"][: args.max_windows]
        ctx["gemini_calls"] = (
            len(ctx["wer"])
            + (len(ctx["interp"]) if args.mode in ("mt", "all") else 0)
            + (len(ctx["interp"]) if args.mode in ("e2e", "all") else 0)
        )

    if args.dry_run:
        print(
            f"[dry-run] meeting={args.meeting_id} mode={args.mode} model={args.model}\n"
            f"  ASR gold windows: {len(ctx['wer'])}\n"
            f"  interpreter gold windows: {len(ctx['interp'])}\n"
            f"  local MT: {'on' if ctx['local_mt'] else 'off'}\n"
            f"  planned Gemini calls: {ctx['gemini_calls']}"
        )
        return 0

    try:
        results = asyncio.run(run(ctx, args.model, args.mode, with_comet=args.with_comet))
    except GeminiError as exc:
        print(f"gemini error: {exc}", file=sys.stderr)
        return 1

    comparison = {
        "meeting": args.meeting_id,
        "model": args.model,
        "generated_at": ts,
        "consent": True,
        "key_fingerprint": _key_fingerprint(),
        "gemini_calls": ctx["gemini_calls"],
        "results": results,
    }
    out_dir = write_outputs(comparison, ts)
    print(build_report(comparison))
    print(f"\nwrote {out_dir}/comparison.json + report.md")
    print(json.dumps({"summary": _strip_windows(results)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
