"""Deep, repeatable post-meeting analysis.

Reads a finalized meeting's journal + speaker artifacts and produces a
structured report (overview, speaker breakdown, professional-interpreter
sections, translation-quality findings, redaction summary). Deterministic and
GPU-free: it reasons over the durable transcript, it does not re-run models.
"""

from __future__ import annotations

from meeting_scribe.analysis.meeting_analysis import (
    analyze_meeting,
    render_markdown,
)

__all__ = ["analyze_meeting", "render_markdown"]
