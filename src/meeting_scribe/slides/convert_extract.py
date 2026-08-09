"""Pure PPTX text/notes/thumbnail extraction.

Extracted from ``convert.py`` to keep both modules under the size
ceiling. These functions parse a .pptx and pull out structured text,
speaker notes, and the embedded preview thumbnail - no rendering.
"""

from __future__ import annotations

import logging
import zipfile
from pathlib import Path

from meeting_scribe.slides.models import SlideText, TextRun, ValidationResult

logger = logging.getLogger(__name__)


def validate_pptx_contents(pptx_path: Path) -> ValidationResult:
    """Validate a PPTX file - just check it's parseable and count slides."""
    if not zipfile.is_zipfile(pptx_path):
        return ValidationResult(valid=False, error="Not a valid ZIP/PPTX file")

    try:
        from pptx import Presentation

        prs = Presentation(str(pptx_path))
        slide_count = len(prs.slides)

        if slide_count == 0:
            return ValidationResult(valid=False, error="Presentation has no slides")

        return ValidationResult(
            valid=True,
            slide_count=slide_count,
            slide_width=int(prs.slide_width) if prs.slide_width else 0,
            slide_height=int(prs.slide_height) if prs.slide_height else 0,
        )

    except Exception as exc:
        return ValidationResult(valid=False, error=f"Failed to parse PPTX: {exc}")


# ── Text extraction ──────────────────────────────────────────


def _iter_shapes_recursive(shapes):
    """Yield every shape under ``shapes``, descending into GROUP shapes.

    python-pptx's default ``slide.shapes`` only iterates the top-level
    container - anything inside a group is invisible. This walker fixes the
    most common "text was on the slide but didn't appear in extract" bug.
    """
    try:
        from pptx.enum.shapes import MSO_SHAPE_TYPE
    except Exception:  # pragma: no cover - pptx not installed
        MSO_SHAPE_TYPE = None  # type: ignore[assignment]

    for shape in shapes:
        is_group = (
            MSO_SHAPE_TYPE is not None
            and getattr(shape, "shape_type", None) == MSO_SHAPE_TYPE.GROUP
        )
        if is_group:
            yield from _iter_shapes_recursive(shape.shapes)
        else:
            yield shape


def extract_text_from_pptx(pptx_path: Path) -> list[SlideText]:
    """Extract all text runs from a PPTX with formatting metadata.

    Returns one SlideText per slide, each containing TextRun objects
    with stable IDs for round-trip translation.

    Walks group shapes recursively. ``shape_id`` is unique per slide in
    OOXML regardless of nesting depth, so the existing run-id format keeps
    its uniqueness contract.
    """
    from pptx import Presentation

    prs = Presentation(str(pptx_path))
    slides: list[SlideText] = []

    for slide_idx, slide in enumerate(prs.slides):
        slide_text = SlideText(index=slide_idx)

        for shape in _iter_shapes_recursive(slide.shapes):
            if shape.has_text_frame:
                for para_idx, para in enumerate(shape.text_frame.paragraphs):
                    for run_idx, run in enumerate(para.runs):
                        text = run.text.strip()
                        if not text:
                            continue

                        run_id = f"s{slide_idx}_sh{shape.shape_id}_p{para_idx}_r{run_idx}"
                        slide_text.runs.append(
                            TextRun(
                                id=run_id,
                                slide_index=slide_idx,
                                shape_id=shape.shape_id,
                                para_index=para_idx,
                                run_index=run_idx,
                                text=text,
                                font_name=run.font.name,
                                font_size=run.font.size,
                                bold=run.font.bold,
                                italic=run.font.italic,
                            )
                        )

            if shape.has_table:
                for row_idx, row in enumerate(shape.table.rows):
                    for col_idx, cell in enumerate(row.cells):
                        for para_idx, para in enumerate(cell.text_frame.paragraphs):
                            for run_idx, run in enumerate(para.runs):
                                text = run.text.strip()
                                if not text:
                                    continue

                                run_id = (
                                    f"s{slide_idx}_sh{shape.shape_id}"
                                    f"_t{row_idx}x{col_idx}_p{para_idx}_r{run_idx}"
                                )
                                slide_text.runs.append(
                                    TextRun(
                                        id=run_id,
                                        slide_index=slide_idx,
                                        shape_id=shape.shape_id,
                                        para_index=para_idx,
                                        run_index=run_idx,
                                        text=text,
                                        font_name=run.font.name,
                                        font_size=run.font.size,
                                        bold=run.font.bold,
                                        italic=run.font.italic,
                                    )
                                )

        slides.append(slide_text)

    # Secondary pass: extract SmartArt text (python-pptx misses these)
    try:
        from meeting_scribe.slides.smartart import extract_smartart_text

        smartart = extract_smartart_text(pptx_path)
        for slide_idx, texts in smartart.items():
            if slide_idx < len(slides):
                for i, text in enumerate(texts):
                    if text.strip():
                        run_id = f"s{slide_idx}_smartart_{i}"
                        slides[slide_idx].runs.append(
                            TextRun(
                                id=run_id,
                                slide_index=slide_idx,
                                shape_id=0,
                                para_index=0,
                                run_index=i,
                                text=text.strip(),
                            )
                        )
    except Exception:
        logger.debug("SmartArt extraction skipped", exc_info=True)

    return slides


def extract_notes_from_pptx(pptx_path: Path) -> list[str]:
    """Extract speaker notes per slide as plain text.

    Returns ``len(prs.slides)`` strings - empty string for slides with
    no notes. Used by the admin "translation + presentation" view so
    the operator can see the slide's prepared talking points alongside
    the rendered thumbnail.

    python-pptx exposes notes via ``slide.notes_slide.notes_text_frame``;
    we walk paragraphs (preserving newlines) and join. PowerPoint
    auto-creates an empty notes slide on every slide, so a slide with
    no notes still has a notes_slide - we strip the result + drop the
    auto-inserted slide-number placeholder text python-pptx sometimes
    surfaces.
    """
    from pptx import Presentation

    prs = Presentation(str(pptx_path))
    out: list[str] = []
    for slide in prs.slides:
        text = ""
        try:
            if slide.has_notes_slide:
                ns = slide.notes_slide
                tf = getattr(ns, "notes_text_frame", None)
                if tf is not None:
                    paragraphs = []
                    for para in tf.paragraphs:
                        line = "".join(run.text for run in para.runs)
                        paragraphs.append(line)
                    text = "\n".join(paragraphs).strip()
        except Exception:
            logger.debug("notes extract failed for slide", exc_info=True)
            text = ""
        out.append(text)
    return out


def extract_embedded_thumbnail(pptx_path: Path, dest_png: Path) -> bool:
    """Pull the embedded thumbnail (docProps/thumbnail.jpeg) out of a PPTX.

    PowerPoint and Keynote always write a small (~256x144) preview JPEG to
    ``docProps/thumbnail.jpeg`` when saving. Reading it is a sub-50ms
    zip-read with no rendering needed, so it makes a great instant
    placeholder for the first slide while the real LibreOffice render
    runs in the background.

    Converts JPEG → PNG via Pillow so the on-disk file format matches its
    extension (and the HTTP endpoint can advertise image/png honestly).

    Returns True if a thumbnail was extracted and saved as ``dest_png``.
    Falsy if the file doesn't have one (often the case for python-pptx
    or Google Slides exports).
    """
    candidates = (
        "docProps/thumbnail.jpeg",
        "docProps/thumbnail.jpg",
        "docProps/thumbnail.png",
    )
    try:
        with zipfile.ZipFile(pptx_path) as zf:
            names = set(zf.namelist())
            for cand in candidates:
                if cand not in names:
                    continue
                data = zf.read(cand)
                if not data:
                    continue
                dest_png.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest_png.with_suffix(dest_png.suffix + ".tmp")
                if cand.endswith(".png"):
                    tmp.write_bytes(data)
                else:
                    # Re-encode JPEG → PNG so MIME type matches the extension
                    try:
                        from io import BytesIO

                        from PIL import Image

                        img = Image.open(BytesIO(data)).convert("RGB")
                        img.save(tmp, format="PNG", optimize=False)
                    except Exception:
                        # Pillow unavailable or decode failed - fall back to
                        # raw write; browsers sniff magic bytes regardless of
                        # the .png extension and render JPEG content fine.
                        tmp.write_bytes(data)
                tmp.replace(dest_png)
                return True
    except zipfile.BadZipFile, OSError:
        logger.debug("No usable embedded thumbnail in %s", pptx_path)
    return False
