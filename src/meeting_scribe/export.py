"""Meeting export utilities.

Generates downloadable exports in various formats:
- Markdown (summary + transcript)
- Plain text (filtered by language)
- ZIP archive (all meeting artifacts)
- Self-contained HTML (paste-into-email)
"""

from __future__ import annotations

import html
import io
import json
import logging
import zipfile
from pathlib import Path

import soundfile as sf  # type: ignore[import-untyped]

from meeting_scribe.server_support.summary_normalize import load_normalized_summary

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000


def _format_timestamp(ms: int) -> str:
    """Format milliseconds as HH:MM:SS."""
    total_s = ms // 1000
    h = total_s // 3600
    m = (total_s % 3600) // 60
    s = total_s % 60
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _load_events_with_corrections(journal_path: Path) -> list[dict]:
    """Load journal events, dedup per segment_id, apply speaker corrections.

    Under multi-target fan-out the journal contains multiple translation
    lines per segment (one per target language). This loader returns ONE
    dict per segment_id with all translations merged into a
    ``translations`` dict keyed by ``target_language``. The single
    ``translation`` slot is preserved (last-done wins) so callers that
    know about only one translation still work. Events are emitted in
    first-seen order to preserve meeting chronology.
    """
    merged: dict[str, dict] = {}
    order: list[str] = []
    corrections: dict[str, str] = {}  # segment_id → speaker_name

    for raw in journal_path.read_text().splitlines():
        if not raw.strip():
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue

        if entry.get("type") == "speaker_correction":
            corrections[entry["segment_id"]] = entry["speaker_name"]
            continue
        if not (entry.get("is_final") and entry.get("text")):
            continue

        sid = entry.get("segment_id")
        if not sid:
            continue

        existing = merged.get(sid)
        if existing is None:
            # First sighting - seed with a shallow copy and init translations map.
            seed = dict(entry)
            seed["translations"] = {}
            tr = entry.get("translation") or {}
            tlang = tr.get("target_language") or ""
            if tlang and tr.get("text"):
                seed["translations"][tlang] = tr
            merged[sid] = seed
            order.append(sid)
        else:
            # Higher-rev ASR text replaces source; later translations fold in.
            if entry.get("revision", 0) >= existing.get("revision", 0):
                existing["text"] = entry.get("text", existing.get("text", ""))
                existing["revision"] = entry.get("revision", existing.get("revision", 0))
                existing["language"] = entry.get("language", existing.get("language"))
                if entry.get("speakers"):
                    existing["speakers"] = entry["speakers"]
            tr = entry.get("translation") or {}
            tlang = tr.get("target_language") or ""
            if tlang and tr.get("text"):
                existing["translations"][tlang] = tr
                # Keep the flat .translation slot populated with the last
                # non-empty done translation for single-target consumers.
                existing["translation"] = tr

    for sid, event in merged.items():
        if sid in corrections:
            new_name = corrections[sid]
            speakers = event.get("speakers", [])
            if speakers:
                speakers[0]["identity"] = new_name
                speakers[0]["display_name"] = new_name

    # Redact at the output boundary. Couples the source with every per-language
    # translation in the merged ``translations`` map, so a banned term caught in
    # any language is redacted across all of them in the exported transcript.
    from meeting_scribe import content_filter

    return [content_filter.redact_event(merged[sid]) for sid in order]


def transcript_to_text(journal_path: Path, lang: str | None = None) -> str:
    """Convert journal.jsonl to plain text, optionally filtered by language.

    Args:
        journal_path: Path to journal.jsonl
        lang: "en" or "ja" to filter. None for all languages.

    Returns:
        Plain text transcript with speaker attribution and timestamps.
    """
    events = _load_events_with_corrections(journal_path)
    lines = []

    for e in events:
        event_lang = e.get("language", "unknown")
        text = e.get("text", "")
        translations = e.get("translations") or {}
        # Back-compat: legacy entries only have the flat .translation slot.
        if not translations:
            legacy = e.get("translation") or {}
            tlang = legacy.get("target_language") or ""
            if tlang and legacy.get("text"):
                translations = {tlang: legacy}

        if lang:
            if event_lang == lang:
                output_text = text
            elif lang in translations and translations[lang].get("text"):
                output_text = translations[lang]["text"]
            else:
                continue
        else:
            output_text = text
            for tlang in sorted(translations):
                trans_text = translations[tlang].get("text")
                if trans_text:
                    output_text += f" [{tlang}: {trans_text}]"

        speakers = e.get("speakers", [])
        if speakers:
            speaker = (
                speakers[0].get("identity")
                or speakers[0].get("display_name")
                or f"Speaker {speakers[0].get('cluster_id', '?')}"
            )
        else:
            speaker = "Unknown"

        timestamp = _format_timestamp(e.get("start_ms", 0))
        lines.append(f"[{timestamp}] {speaker}: {output_text}")

    return "\n".join(lines)


def meeting_to_markdown(meeting_dir: Path) -> str:
    """Generate a Markdown export with summary and transcript."""
    lines = []

    # Header
    meta_path = meeting_dir / "meta.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text())
        lines.append(f"# Meeting {meta.get('meeting_id', 'Unknown')}")
        lines.append("")
        lines.append(f"**Date:** {meta.get('created_at', 'Unknown')}")
        # Calculate duration from audio if available
        pcm_path = meeting_dir / "audio" / "recording.pcm"
        if pcm_path.exists():
            dur_s = pcm_path.stat().st_size / (SAMPLE_RATE * 2)
            lines.append(f"**Duration:** {_format_timestamp(int(dur_s * 1000))}")
        lines.append("")

    # Summary
    summary_path = meeting_dir / "summary.json"
    if summary_path.exists():
        summary = json.loads(summary_path.read_text())
        is_v2 = bool(summary.get("key_insights"))

        if summary.get("executive_summary"):
            lines.append("## Executive Summary")
            lines.append("")
            lines.append(summary["executive_summary"])
            lines.append("")

        if is_v2 and summary.get("named_entities"):
            entities = summary["named_entities"]
            has_any = any(entities.get(k) for k in ("companies", "people", "products", "accounts"))
            if has_any:
                lines.append("## Named Entities")
                lines.append("")
                for category in ("companies", "people", "products", "accounts"):
                    items = entities.get(category, [])
                    if items:
                        label = category.capitalize()
                        lines.append(f"**{label}:** {', '.join(items)}")
                lines.append("")

        if is_v2 and summary.get("key_insights"):
            lines.append("## Key Insights")
            lines.append("")
            for i, insight in enumerate(summary["key_insights"], 1):
                speakers = insight.get("speakers", [])
                speaker_str = f" ({', '.join(speakers)})" if speakers else ""
                lines.append(f"### {i}. {insight['title']}{speaker_str}")
                lines.append("")
                lines.append(insight.get("description", ""))
                lines.append("")

        if summary.get("action_items"):
            lines.append("## Action Items")
            lines.append("")
            if is_v2:
                # Group by category
                by_cat: dict[str, list] = {}
                for a in summary["action_items"]:
                    cat = a.get("category", "General")
                    by_cat.setdefault(cat, []).append(a)
                for cat, items in by_cat.items():
                    lines.append(f"### {cat}")
                    lines.append("")
                    for a in items:
                        assignee = f" @{a['assignee']}" if a.get("assignee") else ""
                        due = f" (due: {a['due']})" if a.get("due") else ""
                        lines.append(f"- [ ] {a['task']}{assignee}{due}")
                    lines.append("")
            else:
                for a in summary["action_items"]:
                    assignee = f" @{a['assignee']}" if a.get("assignee") else ""
                    due = f" (due: {a['due']})" if a.get("due") else ""
                    lines.append(f"- [ ] {a['task']}{assignee}{due}")
                lines.append("")

        if summary.get("decisions"):
            lines.append("## Decisions")
            lines.append("")
            for d in summary["decisions"]:
                lines.append(f"- {d}")
            lines.append("")

        if summary.get("key_quotes"):
            lines.append("## Key Quotes")
            lines.append("")
            for q in summary["key_quotes"]:
                if isinstance(q, str):
                    lines.append(f'> "{q}"')
                else:
                    speaker = q.get("speaker", "")
                    context = q.get("context", "")
                    attr = f" - {speaker}" if speaker else ""
                    if context:
                        attr += f" ({context})"
                    lines.append(f'> "{q.get("text", "")}"{attr}')
                lines.append("")

        if summary.get("topics"):
            lines.append("## Topics")
            lines.append("")
            for t in summary["topics"]:
                lines.append(f"- **{t['title']}**: {t.get('description', '')}")
            lines.append("")

        if summary.get("speaker_stats"):
            lines.append("## Speaker Statistics")
            lines.append("")
            lines.append("| Speaker | Segments | Speaking Time | % |")
            lines.append("|---------|----------|-------------|---|")
            for s in summary["speaker_stats"]:
                lines.append(
                    f"| {s['name']} | {s['segments']} | {s['speaking_seconds']}s | {s['pct']}% |"
                )
            lines.append("")

    # Transcript
    journal_path = meeting_dir / "journal.jsonl"
    if journal_path.exists():
        lines.append("## Full Transcript")
        lines.append("")
        lines.append(transcript_to_text(journal_path))

    return "\n".join(lines)


# ── Self-contained HTML export (paste-into-email) ────────────────────
#
# Targets Outlook Classic / Microsoft Word HTML rendering as the
# baseline (Gmail / Outlook web / Apple Mail are all more permissive,
# so what works in Outlook works elsewhere). Word's HTML engine
# enforces a hard rule set:
#
# * Most CSS is dropped from <div> and <span>. <p> margin behavior
# is unreliable.
# * Reliable styling lives on <table> / <td>, with `cellpadding` /
# `cellspacing` HTML attributes for layout.
# * `display:inline-block`, `border-radius`, `box-shadow`,
# `flexbox`, `grid` are all dropped silently.
# * Calibri / Segoe UI are the safe font stack.
#
# Strategy: render every visible section as a nested <table>. Use
# <td> backgrounds for the "card" look, colored left borders for
# accents, and plain bold-colored inline text where the on-screen
# UI uses pills.

_EMAIL_BG = "#ffffff"
_EMAIL_BG_RAISED = "#f7f5f0"
_EMAIL_BG_DEEP = "#f8f7f4"
_EMAIL_BORDER = "#d8d6d0"
_EMAIL_BORDER_DIM = "#e8e6e2"
_EMAIL_TEXT = "#1a1a1e"
_EMAIL_TEXT_SECONDARY = "#3a3a44"
_EMAIL_TEXT_MUTED = "#6e6e78"
_EMAIL_ACCENT = "#8b6914"

_SPEAKER_PALETTE = ["#c45d20", "#1a6fb5", "#2a8540", "#9b2d7b", "#8b6914", "#b52d2d"]

# Entity-category accent color (just the foreground hue - Outlook
# drops the soft-tinted backgrounds and rounded borders anyway).
_ENTITY_COLOR = {
    "companies": "#1a6fb5",
    "people": "#2a8540",
    "products": "#9b2d7b",
    "accounts": _EMAIL_ACCENT,
}

# Outlook Classic / Word HTML defaults to Calibri; the other entries
# are progressive degradation for non-Outlook clients.
_FONT_STACK = "Calibri, 'Segoe UI', 'Helvetica Neue', Arial, sans-serif"
_FONT_MONO = "Consolas, 'JetBrains Mono', 'Courier New', monospace"


def _e(s: object) -> str:
    """HTML-escape any value, coerced to string. ``None`` → empty."""
    return html.escape("" if s is None else str(s))


def _section_heading(text: str) -> str:
    """Section heading as a <td>-styled table row (avoids the
    inconsistent <h4>/<p> margin behavior of Word HTML)."""
    style = (
        f"font-family:{_FONT_STACK};font-size:13px;font-weight:700;"
        f"color:{_EMAIL_ACCENT};letter-spacing:1px;text-transform:uppercase;"
        "padding:18px 0 8px 0"
    )
    return (
        '<table cellpadding="0" cellspacing="0" border="0" width="100%" '
        f'role="presentation"><tr><td style="{style}">{_e(text)}</td></tr></table>'
    )


def _paragraph(text: str, *, size: int = 14, color: str | None = None) -> str:
    color = color or _EMAIL_TEXT_SECONDARY
    style = (
        f"font-family:{_FONT_STACK};font-size:{size}px;line-height:1.65;"
        f"color:{color};padding:0 0 8px 0"
    )
    return (
        '<table cellpadding="0" cellspacing="0" border="0" width="100%" '
        f'role="presentation"><tr><td style="{style}">{_e(text)}</td></tr></table>'
    )


def _meta_chip_row(summary: dict, meeting_id: str) -> str:
    """Header strip with duration / speakers / segments / langs /
    meeting-id. Rendered as a single <table> row of <td> chips
    because Outlook ignores `display:inline-block` on <span>."""
    meta = summary.get("metadata") or {}
    dur_min = meta.get("duration_min") or 0
    if dur_min >= 60:
        duration_str = f"{int(dur_min // 60)}h {round(dur_min % 60)}m"
    else:
        duration_str = f"{round(dur_min)}m"
    num_speakers = meta.get("num_speakers") or len(summary.get("speaker_stats") or []) or 0
    speaker_label = f"{num_speakers} speaker{'s' if num_speakers != 1 else ''}"
    num_segments = meta.get("num_segments") or "-"
    langs = " / ".join(str(lang).upper() for lang in (meta.get("languages") or []))

    chips: list[str] = [duration_str, speaker_label, f"{num_segments} segments"]
    if langs:
        chips.append(langs)
    if meeting_id:
        chips.append(f"id: {meeting_id}")

    chip_cell_style = (
        f"font-family:{_FONT_MONO};font-size:11px;font-weight:500;"
        f"color:{_EMAIL_TEXT_MUTED};background:{_EMAIL_BG_DEEP};"
        f"border:1px solid {_EMAIL_BORDER_DIM};padding:4px 10px"
    )
    cells = "".join(
        f'<td style="{chip_cell_style}">{_e(c)}</td>'
        f'<td style="font-size:1px;line-height:1px;width:8px">&nbsp;</td>'
        for c in chips
    )
    return (
        '<table cellpadding="0" cellspacing="0" border="0" '
        'role="presentation" style="margin:0 0 14px 0">'
        f"<tr>{cells}</tr></table>"
    )


def _entity_row_html(category: str, items: list[str]) -> str:
    color = _ENTITY_COLOR.get(category, _EMAIL_TEXT_SECONDARY)
    label_style = (
        f"font-family:{_FONT_STACK};font-size:11px;font-weight:700;"
        f"color:{_EMAIL_TEXT_MUTED};letter-spacing:1px;text-transform:uppercase;"
        "width:90px;padding:4px 12px 4px 0;vertical-align:top"
    )
    values_style = (
        f"font-family:{_FONT_STACK};font-size:13px;font-weight:600;"
        f"color:{color};padding:4px 0;line-height:1.6"
    )
    # Use bullet separators between values (Word renders these
    # reliably; pills with rounded backgrounds do not).
    joined = "  •  ".join(_e(it) for it in items)
    return (
        f"<tr>"
        f'<td style="{label_style}">{_e(category.capitalize())}</td>'
        f'<td style="{values_style}">{joined}</td>'
        f"</tr>"
    )


def _insight_card_html(i: int, insight: dict) -> str:
    """Insight as a single bordered cell with a colored left bar.
    Two stacked rows inside: badge+title, description, speakers."""
    title = insight.get("title", "")
    description = insight.get("description", "") or ""
    speakers = [s for s in (insight.get("speakers") or []) if isinstance(s, str) and s]

    badge_style = (
        f"font-family:{_FONT_MONO};font-size:11px;font-weight:700;"
        f"color:{_EMAIL_ACCENT};background:{_EMAIL_BG_DEEP};"
        "padding:3px 7px;width:1%;white-space:nowrap;vertical-align:top"
    )
    title_style = (
        f"font-family:{_FONT_STACK};font-size:15px;font-weight:700;"
        f"color:{_EMAIL_TEXT};padding:2px 0 0 10px;vertical-align:top"
    )
    body_rows = []
    for para in description.split("\n\n"):
        para = para.strip()
        if not para:
            continue
        body_rows.append(
            '<tr><td colspan="2" style="'
            f"font-family:{_FONT_STACK};font-size:13px;line-height:1.65;"
            f'color:{_EMAIL_TEXT_SECONDARY};padding:8px 0 0 0">'
            f"{_e(para)}</td></tr>"
        )
    speakers_row = ""
    if speakers:
        speakers_row = (
            '<tr><td colspan="2" style="'
            f"font-family:{_FONT_STACK};font-size:12px;font-weight:600;"
            f'color:{_EMAIL_ACCENT};padding:8px 0 0 0">'
            f"Speakers: {_e(' · '.join(speakers))}</td></tr>"
        )

    return (
        '<table cellpadding="0" cellspacing="0" border="0" width="100%" '
        f'role="presentation" style="margin:0 0 12px 0;background:{_EMAIL_BG_RAISED};'
        f'border-left:3px solid {_EMAIL_ACCENT}">'
        '<tr><td style="padding:12px 16px">'
        '<table cellpadding="0" cellspacing="0" border="0" width="100%" role="presentation">'
        f'<tr><td style="{badge_style}">{i:02d}</td>'
        f'<td style="{title_style}">{_e(title)}</td></tr>'
        + "".join(body_rows)
        + speakers_row
        + "</table>"
        + "</td></tr></table>"
    )


def _action_row_html(task: str, assignee: str | None, due: str | None) -> str:
    bullet_style = (
        f"font-family:{_FONT_STACK};font-size:14px;color:{_EMAIL_ACCENT};"
        "width:1%;padding:4px 8px 4px 0;vertical-align:top;font-weight:700"
    )
    task_style = (
        f"font-family:{_FONT_STACK};font-size:13px;color:{_EMAIL_TEXT};"
        "padding:4px 0;line-height:1.55;vertical-align:top"
    )
    suffix = ""
    if assignee:
        suffix += f' <b style="color:{_EMAIL_ACCENT};font-weight:700">@{_e(assignee)}</b>'
    if due:
        suffix += f' <i style="color:{_EMAIL_TEXT_MUTED}">(due: {_e(due)})</i>'
    return (
        f'<tr><td style="{bullet_style}">▸</td>'
        f'<td style="{task_style}">{_e(task)}{suffix}</td></tr>'
    )


def _action_category_label(text: str) -> str:
    style = (
        f"font-family:{_FONT_STACK};font-size:12px;font-weight:700;"
        f"color:{_EMAIL_ACCENT};letter-spacing:0.5px;"
        f"padding:10px 0 4px 0;border-bottom:1px solid {_EMAIL_BORDER_DIM}"
    )
    return f'<tr><td colspan="2" style="{style}">{_e(text)}</td></tr>'


def _quote_html(text: str, speaker: str, context: str) -> str:
    """Italic-styled quote with a colored left bar. <td> with
    `border-left` renders reliably in Word HTML."""
    quote_style = (
        f"font-family:{_FONT_STACK};font-size:14px;line-height:1.6;"
        f"color:{_EMAIL_TEXT_SECONDARY};font-style:italic;"
        f"padding:6px 14px;border-left:3px solid {_EMAIL_ACCENT}"
    )
    attr_pieces: list[str] = []
    if speaker:
        attr_pieces.append(f'<b style="color:{_EMAIL_TEXT}">{_e(speaker)}</b>')
    if context:
        attr_pieces.append(_e(context))
    attribution = ""
    if attr_pieces:
        attribution = (
            '<tr><td style="'
            f"font-family:{_FONT_STACK};font-size:12px;"
            f"color:{_EMAIL_TEXT_MUTED};padding:4px 14px 0;"
            f'border-left:3px solid {_EMAIL_ACCENT}">'
            f"- {' · '.join(attr_pieces)}</td></tr>"
        )
    return (
        '<table cellpadding="0" cellspacing="0" border="0" width="100%" '
        'role="presentation" style="margin:0 0 10px 0">'
        f'<tr><td style="{quote_style}">&ldquo;{_e(text)}&rdquo;</td></tr>'
        f"{attribution}</table>"
    )


def _topic_row_html(i: int, title: str, description: str) -> str:
    badge_style = (
        f"font-family:{_FONT_MONO};font-size:11px;font-weight:700;"
        f"color:{_EMAIL_ACCENT};background:{_EMAIL_BG_DEEP};"
        "padding:3px 7px;width:1%;white-space:nowrap;vertical-align:top"
    )
    title_style = (
        f"font-family:{_FONT_STACK};font-size:13px;font-weight:700;"
        f"color:{_EMAIL_TEXT};padding:2px 0 0 10px;vertical-align:top"
    )
    desc_style = (
        f"font-family:{_FONT_STACK};font-size:12px;line-height:1.55;"
        f"color:{_EMAIL_TEXT_SECONDARY};padding:4px 0 0 10px"
    )
    return (
        f'<tr><td style="{badge_style}">{i:02d}</td>'
        f'<td style="{title_style}">{_e(title)}</td></tr>'
        f'<tr><td></td><td style="{desc_style}">{_e(description)}</td></tr>'
        '<tr><td colspan="2" style="font-size:1px;line-height:1px;padding:4px 0">&nbsp;</td></tr>'
    )


def _speaker_stat_row_html(name: str, pct: float, color: str) -> str:
    """Speaker participation row: name | colored bar | percent.
    Nested <table> for the bar - Word HTML renders <td width=N%>
    backgrounds reliably; <div style="width:%"> doesn't."""
    pct_int = max(0, min(100, round(pct)))
    bar_width = max(3, pct_int)
    name_style = (
        f"font-family:{_FONT_STACK};font-size:13px;font-weight:600;"
        f"color:{_EMAIL_TEXT};padding:4px 12px 4px 0;white-space:nowrap;"
        "vertical-align:middle"
    )
    bar_cell_style = "padding:4px 12px 4px 0;width:100%;vertical-align:middle"
    pct_style = (
        f"font-family:{_FONT_MONO};font-size:12px;color:{_EMAIL_TEXT_MUTED};"
        "text-align:right;white-space:nowrap;vertical-align:middle;padding:4px 0"
    )
    return (
        "<tr>"
        f'<td style="{name_style}">'
        f'<font color="{color}">●</font>&nbsp; {_e(name)}'
        "</td>"
        f'<td style="{bar_cell_style}">'
        '<table cellpadding="0" cellspacing="0" border="0" width="100%" '
        f'role="presentation" style="height:8px;background:{_EMAIL_BG_DEEP};'
        f'border:1px solid {_EMAIL_BORDER_DIM}"><tr>'
        f'<td width="{bar_width}%" height="8" style="background:{color};'
        'font-size:1px;line-height:1px">&nbsp;</td>'
        '<td width="" style="font-size:1px;line-height:1px">&nbsp;</td>'
        "</tr></table></td>"
        f'<td style="{pct_style}">{pct_int}%</td>'
        "</tr>"
    )


def meeting_to_email_html(meeting_dir: Path, lang: str | None = None) -> str:
    """Render the meeting summary as a self-contained, email-safe HTML
    document tuned for Outlook Classic / Microsoft Word HTML.

    ``lang``: optional ISO code (e.g. ``"ja"``). When given AND the
    translated cache (``summary_{lang}.json``) exists, exports the
    translated summary so "Copy for email" reflects whatever the
    operator currently has selected in the summary modal.

    Output mirrors the on-screen summary panel (executive summary,
    named entities, key insights, action items, decisions, key quotes,
    topics). The meta-chip header strip + Speaker Participation block
    are intentionally NOT rendered - see the in-modal layout cleanup
    on 2026-05-26 (the email-paste output stays aligned with what the
    operator sees on screen).

    All layout is nested <table>; all styling lives on <td>. No CSS
    Grid, no flexbox, no `display:inline-block`, no `border-radius`,
    no `<style>`, no animations - Word HTML would strip them and the
    formatting would collapse on paste.

    Reads the summary via ``load_normalized_summary`` so any operator
    rename in ``detected_speakers.json`` is already applied.
    """
    summary = load_normalized_summary(meeting_dir, lang=lang) or {}

    # Layout aligned with the in-modal summary view (operator feedback
    # 2026-05-26): no meta-chip header strip and no Speaker
    # Participation block - the executive summary is the first thing
    # on the page so what gets pasted into email matches what the
    # operator saw on screen. ``_meta_chip_row`` is kept in this file
    # so re-introducing it (e.g. for a "detailed report" variant) is
    # one append away.
    body_rows: list[str] = []

    es = summary.get("executive_summary")
    if es:
        body_rows.append(_section_heading("Executive Summary"))
        body_rows.append(_paragraph(es))

    entities = summary.get("named_entities") or {}
    entity_rows: list[str] = []
    for category in ("companies", "people", "products", "accounts"):
        items = entities.get(category) or []
        if items:
            entity_rows.append(_entity_row_html(category, items))
    if entity_rows:
        body_rows.append(_section_heading("Mentioned"))
        body_rows.append(
            '<table cellpadding="0" cellspacing="0" border="0" width="100%" '
            'role="presentation">' + "".join(entity_rows) + "</table>"
        )

    insights = summary.get("key_insights") or []
    if insights:
        body_rows.append(_section_heading("Key Insights"))
        for i, insight in enumerate(insights, 1):
            if isinstance(insight, dict):
                body_rows.append(_insight_card_html(i, insight))

    actions = summary.get("action_items") or []
    if actions:
        body_rows.append(_section_heading("Action Items"))
        by_cat: dict[str, list[dict]] = {}
        for a in actions:
            if isinstance(a, dict):
                by_cat.setdefault(a.get("category") or "General", []).append(a)
        action_rows: list[str] = []
        for cat, items in by_cat.items():
            action_rows.append(_action_category_label(cat))
            for a in items:
                action_rows.append(
                    _action_row_html(a.get("task", ""), a.get("assignee"), a.get("due"))
                )
        body_rows.append(
            '<table cellpadding="0" cellspacing="0" border="0" width="100%" '
            'role="presentation">' + "".join(action_rows) + "</table>"
        )

    decisions = summary.get("decisions") or []
    if decisions:
        body_rows.append(_section_heading("Decisions"))
        decision_rows = "".join(
            _action_row_html(d, None, None) for d in decisions if isinstance(d, str)
        )
        body_rows.append(
            '<table cellpadding="0" cellspacing="0" border="0" width="100%" '
            f'role="presentation">{decision_rows}</table>'
        )

    quotes = summary.get("key_quotes") or []
    if quotes:
        body_rows.append(_section_heading("Key Quotes"))
        for q in quotes:
            if isinstance(q, str):
                body_rows.append(_quote_html(q, "", ""))
            elif isinstance(q, dict):
                body_rows.append(
                    _quote_html(
                        q.get("text") or "",
                        q.get("speaker") or "",
                        q.get("context") or "",
                    )
                )

    topics = summary.get("topics") or []
    if topics:
        body_rows.append(_section_heading("Topics"))
        topic_rows = "".join(
            _topic_row_html(i, t.get("title", ""), t.get("description", ""))
            for i, t in enumerate(topics, 1)
            if isinstance(t, dict)
        )
        body_rows.append(
            '<table cellpadding="0" cellspacing="0" border="0" width="100%" '
            f'role="presentation">{topic_rows}</table>'
        )

    # Speaker Participation intentionally omitted from the email
    # export - matches the trimmed in-modal layout. The
    # ``_speaker_stat_row_html`` helper stays in this file for any
    # future "detailed report" surface.

    # Outer wrapper <table> centers the content and sets the
    # max width - Word HTML respects <table> widths where it ignores
    # `max-width` on <body>. Widened from 720 → 1440 px (2026-05-26):
    # the prior width wrapped the executive summary to ~80 chars/line
    # when pasted into Gmail / Outlook / Apple Mail, which looked
    # cramped on the recipient's desktop. The ``max-width:100%`` keeps
    # narrow viewports (phone mail clients) from horizontal-scrolling.
    inner = (
        '<table cellpadding="0" cellspacing="0" border="0" width="1440" '
        'role="presentation" style="width:1440px;max-width:100%;'
        f'background:{_EMAIL_BG};color:{_EMAIL_TEXT};font-family:{_FONT_STACK}">'
        f"<tr><td>{''.join(body_rows)}</td></tr></table>"
    )

    return (
        "<!doctype html>"
        '<html lang="en"><head><meta charset="utf-8">'
        # <title> stays generic - paste into Gmail/Outlook only carries
        # body content, but a few clients (Apple Mail) reuse the title
        # as the draft subject. "Meeting Summary" is friendlier there
        # than a uuid.
        "<title>Meeting Summary</title>"
        "</head>"
        '<body style="margin:0;padding:24px;'
        f'background:{_EMAIL_BG};color:{_EMAIL_TEXT};font-family:{_FONT_STACK}">'
        f"{inner}</body></html>"
    )


def meeting_to_zip(meeting_dir: Path) -> bytes:
    """Create a ZIP archive of all meeting artifacts."""
    buf = io.BytesIO()

    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        meeting_id = meeting_dir.name

        # JSON files
        for name in [
            "meta.json",
            "room.json",
            "journal.jsonl",
            "timeline.json",
            "summary.json",
            "detected_speakers.json",
            "speaker_lanes.json",
        ]:
            path = meeting_dir / name
            if path.exists():
                zf.writestr(f"{meeting_id}/{name}", path.read_text())

        # Audio as WAV (convert from PCM)
        pcm_path = meeting_dir / "audio" / "recording.pcm"
        if pcm_path.exists():
            try:
                import numpy as np

                raw = np.frombuffer(pcm_path.read_bytes(), dtype=np.int16)
                audio = raw.astype(np.float32) / 32768.0
                wav_buf = io.BytesIO()
                sf.write(wav_buf, audio, SAMPLE_RATE, format="WAV")
                zf.writestr(f"{meeting_id}/recording.wav", wav_buf.getvalue())
            except Exception as e:
                logger.warning("Failed to convert PCM to WAV for ZIP: %s", e)
                # Include raw PCM as fallback
                zf.write(str(pcm_path), f"{meeting_id}/recording.pcm")

        # Markdown summary
        md = meeting_to_markdown(meeting_dir)
        zf.writestr(f"{meeting_id}/meeting-notes.md", md)

    return buf.getvalue()
