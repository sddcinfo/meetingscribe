"""Core meeting analysis: load the journal, compute findings, render a report."""

from __future__ import annotations

import itertools
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from meeting_scribe import content_data, content_filter

# Japanese homophones that ASR commonly mis-renders into an inappropriate or
# wrong-domain reading. Keyed by the (wrong) transcribed term; value is the
# likely intended term + an English gloss. This is the "professional translator
# area for improvement" signal: a faithful translation of a wrong homophone.
HOMOPHONE_RISK: dict[str, tuple[str, str]] = {
    "性的": ("静的", "static (storage/IT context), read identically as せいてき"),
}

_BUCKET_MS = 5 * 60 * 1000  # 5-minute windows for interpreter-section detection


def _load_final_segments(meeting_dir: Path) -> list[dict[str, Any]]:
    """Final revision per segment_id from journal.jsonl, sorted by start_ms."""
    journal = meeting_dir / "journal.jsonl"
    if not journal.exists():
        return []
    final: dict[str, dict[str, Any]] = {}
    for line in journal.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("type") == "speaker_correction":
            continue
        sid = row.get("segment_id")
        if not sid:
            continue
        if sid not in final or row.get("revision", 0) >= final[sid].get("revision", 0):
            final[sid] = row
    return sorted(final.values(), key=lambda r: r.get("start_ms", 0))


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError, OSError:
        return default


def _primary_cluster(seg: dict[str, Any]) -> int | None:
    """Cluster id of a segment's primary (first) speaker, or None."""
    speakers = seg.get("speakers") or []
    if not speakers:
        return None
    cid = speakers[0].get("cluster_id")
    return cid if isinstance(cid, int) else None


def _cluster_names(detected: list[dict[str, Any]]) -> dict[int, str]:
    """Map cluster_id -> display name from detected_speakers.json."""
    out: dict[int, str] = {}
    for d in detected:
        cid = d.get("cluster_id")
        if isinstance(cid, int):
            out[cid] = d.get("display_name") or f"Speaker {d.get('seq_index')}"
    return out


def _fmt_ts(ms: int) -> str:
    s = int(ms) // 1000
    return f"{s // 60:02d}:{s % 60:02d}"


def _overview(segs: list[dict[str, Any]], timeline: dict[str, Any]) -> dict[str, Any]:
    langs = Counter(s.get("language") for s in segs)
    en_words = sum(len((s.get("text") or "").split()) for s in segs if s.get("language") == "en")
    ja_chars = sum(len(s.get("text") or "") for s in segs if s.get("language") == "ja")
    duration_ms = timeline.get("duration_ms") or (segs[-1].get("end_ms", 0) if segs else 0)
    return {
        "duration_ms": duration_ms,
        "duration_hms": _fmt_ts(duration_ms),
        "segments": len(segs),
        "language_counts": dict(langs),
        "en_word_count": en_words,
        "ja_char_count": ja_chars,
    }


def _speaker_rollup(
    segs: list[dict[str, Any]], detected: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    cid_to_name = _cluster_names(detected)
    lang_by_speaker: dict[str, Counter] = defaultdict(Counter)
    ms_by_speaker: dict[str, int] = defaultdict(int)
    for s in segs:
        cid = _primary_cluster(s)
        if cid is None:
            continue
        who = cid_to_name.get(cid, f"Cluster {cid}")
        lang_by_speaker[who][s.get("language")] += 1
        ms_by_speaker[who] += max(0, s.get("end_ms", 0) - s.get("start_ms", 0))
    rows: list[dict[str, Any]] = []
    for who in sorted(lang_by_speaker, key=lambda w: -ms_by_speaker[w]):
        mix = lang_by_speaker[who]
        total = sum(mix.values())
        # Collapse the noisy ASR language tags to the en/ja axis: anything that
        # is not English counts toward the non-English (mostly JA) side, so a
        # misdetected zh/ko tag on a Japanese turn does not hide a bilingual
        # speaker.
        en = mix.get("en", 0)
        non_en = total - en
        rows.append(
            {
                "speaker": who,
                "segments": total,
                "speaking_ms": ms_by_speaker[who],
                "language_mix": dict(mix),
                "bilingual": en >= max(3, total * 0.15) and non_en >= max(3, total * 0.15),
            }
        )
    return rows


def _interpreter_sections(segs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """5-min windows dominated by short, alternating EN<->JA turns."""
    buckets: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for s in segs:
        buckets[s.get("start_ms", 0) // _BUCKET_MS].append(s)
    out: list[dict[str, Any]] = []
    for b in sorted(buckets):
        window = buckets[b]
        if len(window) < 4:
            continue
        flips = sum(
            1 for a, c in itertools.pairwise(window) if a.get("language") != c.get("language")
        )
        durs = [max(0, s.get("end_ms", 0) - s.get("start_ms", 0)) for s in window]
        durs.sort()
        median_dur = durs[len(durs) // 2]
        flip_rate = flips / max(1, len(window) - 1)
        if flip_rate >= 0.4 and median_dur <= 12000:
            out.append(
                {
                    "start_ms": b * _BUCKET_MS,
                    "end_ms": (b + 1) * _BUCKET_MS,
                    "range": f"{_fmt_ts(b * _BUCKET_MS)}-{_fmt_ts((b + 1) * _BUCKET_MS)}",
                    "segments": len(window),
                    "flip_rate": round(flip_rate, 2),
                    "median_turn_s": round(median_dur / 1000, 1),
                }
            )
    return out


def _translation_findings(segs: list[dict[str, Any]]) -> dict[str, Any]:
    homophone_hits: list[dict[str, Any]] = []
    mismatch: list[dict[str, Any]] = []
    untranslated = 0
    redaction_count = 0
    redaction_by_lang: Counter = Counter()
    dell_garbles: Counter = Counter()
    corrections = content_data.load_dell_corrections()

    for s in segs:
        text = s.get("text") or ""
        tr = s.get("translation") or {}
        tr_text = tr.get("text") or ""

        for bad, (good, gloss) in HOMOPHONE_RISK.items():
            if bad in text:
                homophone_hits.append(
                    {
                        "at": _fmt_ts(s.get("start_ms", 0)),
                        "transcribed": bad,
                        "likely_intended": good,
                        "note": gloss,
                    }
                )

        if tr.get("status") not in {"done", None} or (
            s.get("language") and not tr_text and tr.get("status") == "failed"
        ):
            untranslated += 1
        reason = tr.get("reason")
        if isinstance(reason, str) and reason.startswith("source_language_mismatch"):
            mismatch.append({"at": _fmt_ts(s.get("start_ms", 0)), "reason": reason})

        for _, sf in (("src", text), ("tr", tr_text)):
            _, flags = content_filter.redact_professional(sf)
            redaction_count += len(flags)
            for f in flags:
                redaction_by_lang[f.language] += 1

        low = text.lower()
        for mishear in corrections:
            if mishear.lower() in low:
                dell_garbles[mishear] += 1

    return {
        "homophone_risks": homophone_hits,
        "source_language_mismatches": mismatch,
        "untranslated_segments": untranslated,
        "redactions_total": redaction_count,
        "redactions_by_language": dict(redaction_by_lang),
        "dell_term_garbles": dict(dell_garbles),
    }


def analyze_meeting(meeting_dir: Path) -> dict[str, Any]:
    """Build the full analysis report dict for a finalized meeting."""
    meeting_dir = Path(meeting_dir)
    segs = _load_final_segments(meeting_dir)
    timeline = _read_json(meeting_dir / "timeline.json", {})
    detected = _read_json(meeting_dir / "detected_speakers.json", [])
    meta = _read_json(meeting_dir / "meta.json", {})

    overview = _overview(segs, timeline)
    speakers = _speaker_rollup(segs, detected if isinstance(detected, list) else [])
    sections = _interpreter_sections(segs)
    findings = _translation_findings(segs)

    interpreter = next((r["speaker"] for r in speakers if r.get("bilingual")), None)

    return {
        "meeting_id": meeting_dir.name,
        "language_pair": meta.get("language_pair"),
        "diarized": bool(detected),
        "overview": overview,
        "speakers": speakers,
        "interpreter_speaker": interpreter,
        "interpreter_sections": sections,
        "findings": findings,
    }


def _md_table(headers: list[str], rows: list[list[Any]]) -> list[str]:
    out = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    for r in rows:
        out.append("| " + " | ".join(str(c) for c in r) + " |")
    return out


def render_markdown(report: dict[str, Any]) -> str:
    o = report["overview"]
    lines: list[str] = []
    lines.append(f"# Meeting analysis: {report['meeting_id']}")
    lines.append("")
    lines.append(
        f"Duration {o['duration_hms']}, {o['segments']} segments, "
        f"languages {o['language_counts']}, "
        f"{o['en_word_count']} EN words / {o['ja_char_count']} JA chars."
    )
    pair = report.get("language_pair")
    if pair:
        lines.append(f"Language pair: {'/'.join(pair)}. Diarized: {report['diarized']}.")
    lines.append("")

    lines.append("## Speakers")
    lines.append("")
    if report["speakers"]:
        rows = [
            [
                r["speaker"],
                r["segments"],
                _fmt_ts(r["speaking_ms"]),
                r["language_mix"],
                "yes" if r["bilingual"] else "",
            ]
            for r in report["speakers"]
        ]
        lines += _md_table(["speaker", "segments", "talk time", "language mix", "bilingual"], rows)
        if report["interpreter_speaker"]:
            lines.append("")
            lines.append(
                f"Likely interpreter: **{report['interpreter_speaker']}** (uses both languages)."
            )
    else:
        lines.append("_No diarization data: run `full-reprocess` with a diarize URL first._")
    lines.append("")

    lines.append("## Professional-interpreter sections")
    lines.append("")
    if report["interpreter_sections"]:
        lines.append(
            "Windows of tight EN<->JA alternation (consecutive interpretation). In "
            "these stretches the system transcribes AND re-translates the human "
            "interpreter, so the displayed translation is a translation of a "
            "translation. Areas for improvement: detect interpreter turns and "
            "suppress the redundant back-translation, or tag them so the double-"
            "translation is not shown as primary."
        )
        lines.append("")
        rows = [
            [s["range"], s["segments"], s["flip_rate"], s["median_turn_s"]]
            for s in report["interpreter_sections"]
        ]
        lines += _md_table(["window", "segments", "flip rate", "median turn (s)"], rows)
    else:
        lines.append("_No consecutive-interpretation windows detected._")
    lines.append("")

    f = report["findings"]
    lines.append("## Translation-quality findings")
    lines.append("")
    lines.append(
        f"- Inappropriate-term redactions: **{f['redactions_total']}** "
        f"(by language: {f['redactions_by_language'] or 'none'})."
    )
    lines.append(f"- Untranslated / failed segments: {f['untranslated_segments']}.")
    lines.append(f"- Source-language mismatches: {len(f['source_language_mismatches'])}.")
    if f["homophone_risks"]:
        lines.append("")
        lines.append("### Homophone mis-transcriptions (root cause of bad translations)")
        rows = [
            [h["at"], h["transcribed"], h["likely_intended"], h["note"]]
            for h in f["homophone_risks"]
        ]
        lines += _md_table(["at", "transcribed", "likely intended", "note"], rows)
    if f["dell_term_garbles"]:
        lines.append("")
        lines.append(f"### Dell/storage term garbles: {f['dell_term_garbles']}")
    lines.append("")
    return "\n".join(lines)
