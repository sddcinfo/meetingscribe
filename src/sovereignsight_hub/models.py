"""The one datum the display path carries: a bilingual line for the lens.

A meeting-scribe ``TranscriptEvent`` (parsed from the view WS JSON) is reduced
to a ``DisplayLine`` only when it qualifies: a final segment whose translation
finished. Keeping this as a frozen dataclass gives a cheap, hashable dedupe key
and keeps the sidecar free of any meeting-scribe import (we treat it as an
external service and consume its JSON shape directly).
"""

from __future__ import annotations

from dataclasses import dataclass

# meeting_scribe.models.TranslationStatus.DONE serialises to this string.
TRANSLATION_STATUS_DONE = "done"


def _norm_lang(code: str) -> str:
    """Normalize a language code to its ISO 639-1 head for comparison.

    ``"en-US"`` / ``"en_US"`` / ``"EN"`` all reduce to ``"en"``; an empty or
    missing code stays ``""``. Copied (not imported) from the server's
    ``server_support/translation_demand._norm_lang`` because the sidecar
    deliberately holds no meeting-scribe import. Without it a raw event
    ``language`` of ``"EN"`` or ``"en-US"`` would never match the lowercased,
    region-stripped meeting pair, and every caption would be dropped before the
    writer (the "frames capture but zero captions" symptom).
    """
    if not code:
        return ""
    head = code.strip().split("-", 1)[0].split("_", 1)[0]
    return head.lower()


@dataclass(frozen=True)
class SendOutcome:
    """What actually happened to a line the writer was asked to push.

    The lens quality-check must only ever score a frame against text that
    reached the wire: a ``DisplayLine`` can be dropped by queue backpressure or
    by a writer timeout/reconnect, so ``send`` reports whether the write landed
    plus the wire ``seq`` and the wall-clock ``ts`` it landed at. The capture
    coordinator keeps a small window of DELIVERED outcomes and associates each
    screenshot with the ones whose ts is near the capture (timing tolerant).
    """

    line: DisplayLine
    delivered: bool
    ts: float
    seq: int | None = None


@dataclass(frozen=True)
class DisplayLine:
    """One bilingual line: original text plus its finished translation."""

    segment_id: str
    revision: int
    original: str
    translation: str
    target_language: str
    # The language actually spoken for this line: the ASR/source language of
    # ``original``. Carried so the sidecar can pin each language to a FIXED lens
    # slot regardless of who spoke (see :func:`place_bilingual`); without it the
    # two columns swap sides every time the speaker's language flips. Read from
    # the event's top-level ``language`` field; "" on a legacy event that has
    # none (such a line stays in raw ASR order, never placed). Kept OUT of
    # ``dedupe_key`` since it is derived from the same event, not new identity.
    source_language: str = ""
    # Per-meeting monotonic sequence number stamped by meeting-scribe at its
    # journal + broadcast boundary. Carried verbatim so the sidecar can detect a
    # dropped line across reconnect/restart (Phase 2b + Phase 3 act on it; here
    # we only carry it). None on legacy events or any line without a seq. Kept
    # OUT of ``dedupe_key`` so it never changes dedup identity.
    seq: int | None = None

    @property
    def dedupe_key(self) -> tuple[str, int, str, str]:
        """Identity for dedupe: segment + revision + both text lines.

        Revision is included because ASR refines a segment in place (same
        segment_id, higher revision); the content is included because a
        re-emitted identical revision must collapse to a single push.
        """
        return (self.segment_id, self.revision, self.original, self.translation)


def event_qualifies(obj: object) -> bool:
    """True iff this raw view event is a final segment with a done translation.

    This is the DONE-filter, applied BEFORE dedupe so only completed segments
    ever consume a dedupe slot or reach the glasses. Monolingual segments
    (``translation is None``) never qualify: there is nothing bilingual to show.
    """
    if not isinstance(obj, dict):
        return False
    if not obj.get("is_final"):
        return False
    translation = obj.get("translation")
    if not isinstance(translation, dict):
        return False
    if translation.get("status") != TRANSLATION_STATUS_DONE:
        return False
    # A done translation with no text is nothing to render.
    return bool(translation.get("text"))


def to_display_line(obj: dict) -> DisplayLine:
    """Build a DisplayLine from a qualifying view event.

    Caller must have checked :func:`event_qualifies` first. ``text`` is the
    original ASR line; ``translation.text`` is the finished translation. Both
    are already professionalism/redaction-filtered by meeting-scribe upstream,
    so the sidecar forwards them verbatim.
    """
    translation = obj["translation"]
    seq = obj.get("seq")
    # Normalize both language codes to the pair's own form so a raw ``"EN"`` /
    # ``"en-US"`` places against a lowercased ``("en", "ja")`` pair rather than
    # being dropped as a mismatch.
    return DisplayLine(
        segment_id=str(obj.get("segment_id", "")),
        revision=int(obj.get("revision", 0)),
        original=str(obj.get("text", "")),
        translation=str(translation.get("text", "")),
        target_language=_norm_lang(str(translation.get("target_language", ""))),
        source_language=_norm_lang(str(obj.get("language", ""))),
        seq=seq if isinstance(seq, int) else None,
    )


# Control frames that meeting-scribe broadcasts on the same view stream carrying
# the meeting's active language pair. ``meeting_started`` fires at meeting start;
# ``meeting_meta_changed`` fires when an admin changes the pair mid-meeting
# (ws/admin.py:_set_language_pair); ``meeting_meta`` is the per-connection
# snapshot the view WS sends a freshly attached sidecar so it learns the pair
# (and the privacy flag below) without waiting for the next change. The sidecar
# treats all three as the authoritative source of the pair to pin lens slots to.
_PAIR_EVENT_TYPES = ("meeting_started", "meeting_meta_changed", "meeting_meta")

# Meta frames that carry the ACTIVE meeting id. ``meeting_meta_changed`` is a
# pair-only edit and deliberately omitted here (it must not re-seed the meeting).
_META_EVENT_TYPES = ("meeting_started", "meeting_meta")

# Terminal frames the server sends when the meeting ends. An idle ``meeting_meta``
# snapshot (no meeting_id) reads as terminal too, so a reconnect to an idle
# server clears any stale sidecar state.
_TERMINAL_EVENT_TYPES = ("meeting_stopped", "meeting_cancelled")


@dataclass(frozen=True)
class LensMeetingMeta:
    """The authoritative per-meeting facts the lens capture path needs.

    ``meeting_id`` scopes the memory-backed frame directory. ``ephemeral`` is the
    server's frozen Privacy-Mode decision (informational here, since ALL lens
    frames are memory-backed anyway) and ``instance_id`` is carried for logs;
    both are optional so a minimal frame with just the id is still accepted.
    """

    meeting_id: str
    instance_id: str = ""
    ephemeral: bool = False


def parse_meeting_meta(obj: object) -> LensMeetingMeta | None:
    """Return the active meeting meta from a meta control frame, else None.

    A frame is an active meta when it is one of the meta types AND carries a
    non-empty ``meeting_id``. An idle snapshot (no id) is NOT an active meta;
    it is a terminal signal (see :func:`parse_meeting_end`). A pair-only frame
    or a transcript event returns None and leaves the current meeting untouched.
    """
    if not isinstance(obj, dict):
        return None
    if obj.get("type") not in _META_EVENT_TYPES:
        return None
    meeting_id = obj.get("meeting_id")
    if not isinstance(meeting_id, str) or not meeting_id:
        return None
    instance_id = obj.get("instance_id")
    ephemeral = obj.get("ephemeral")
    return LensMeetingMeta(
        meeting_id=meeting_id,
        instance_id=instance_id if isinstance(instance_id, str) else "",
        ephemeral=ephemeral if isinstance(ephemeral, bool) else False,
    )


def parse_meeting_end(obj: object) -> bool:
    """True when a frame signals the meeting ended (stop/cancel) or the server is idle.

    A ``meeting_meta`` snapshot with no active meeting id is the idle case: a
    sidecar reconnecting to an idle server must clear stale capture state.
    """
    if not isinstance(obj, dict):
        return False
    frame_type = obj.get("type")
    if frame_type in _TERMINAL_EVENT_TYPES:
        return True
    if frame_type == "meeting_meta":
        meeting_id = obj.get("meeting_id")
        return not (isinstance(meeting_id, str) and meeting_id)
    return False


def parse_language_pair(obj: object) -> tuple[str, str] | None:
    """Return the normalized ``(a, b)`` language pair from a control frame.

    A view frame is either a transcript event (no ``type``) or one of the
    control frames in ``_PAIR_EVENT_TYPES`` carrying ``language_pair``. Only a
    bilingual pair (exactly two distinct non-empty codes) yields a slot
    assignment; a monolingual meeting has no bilingual line to place, so this
    returns None and the sidecar leaves the current pair untouched. Codes are
    lowercased and stripped to match the server's own normalization
    (ws/admin.py lowercases before broadcast).
    """
    if not isinstance(obj, dict):
        return None
    if obj.get("type") not in _PAIR_EVENT_TYPES:
        return None
    pair = obj.get("language_pair")
    if not isinstance(pair, list):
        return None
    codes = [p.strip().lower() for p in pair if isinstance(p, str) and p.strip()]
    if len(codes) != 2 or codes[0] == codes[1]:
        return None
    return (codes[0], codes[1])


# The lens display filter (display-only): "both" columns, or a single language.
_LENS_DISPLAY_MODES = ("both", "en", "ja")

# Frames that carry the lens display mode. The dedicated control frame
# ``lens_display_mode_changed`` carries it under ``mode``; the meta frames carry
# it under ``lens_display_mode`` (the per-connection ``meeting_meta`` snapshot is
# the self-heal path a reconnecting sidecar learns the mode from).
_DISPLAY_MODE_META_TYPES = ("meeting_started", "meeting_meta_changed", "meeting_meta")


def parse_lens_display_mode(obj: object) -> str | None:
    """Return the lens display mode (``both``/``en``/``ja``) from a control frame.

    Reads the dedicated ``lens_display_mode_changed`` frame (``mode`` field) AND
    a ``lens_display_mode`` field carried on the meeting_started / meeting_meta /
    meeting_meta_changed frames. Returns None for any other frame, a transcript
    event, or a frame whose mode value is missing or unrecognized, so the sidecar
    leaves the current mode untouched.
    """
    if not isinstance(obj, dict):
        return None
    frame_type = obj.get("type")
    if frame_type == "lens_display_mode_changed":
        raw = obj.get("mode")
    elif frame_type in _DISPLAY_MODE_META_TYPES:
        raw = obj.get("lens_display_mode")
    else:
        return None
    if isinstance(raw, str) and raw in _LENS_DISPLAY_MODES:
        return raw
    return None


def parse_glasses_brightness(obj: object) -> int | None:
    """Return the lens brightness level (0-100) from a ``glasses_brightness_changed``
    control frame, else None.

    Mirrors :func:`parse_lens_display_mode`'s frame-reading shape but for a
    plain 0-100 integer rather than an enum string. Any other frame, a
    transcript event, a missing/non-int ``brightness``, or an out-of-range
    value all return None so the sidecar simply skips it. Unlike the display
    mode there is no meta-snapshot carrier: brightness is never reissued on
    reconnect (it persists on the glasses hardware), so there is nothing to
    self-heal from.
    """
    if not isinstance(obj, dict):
        return None
    if obj.get("type") != "glasses_brightness_changed":
        return None
    raw = obj.get("brightness")
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    if not 0 <= raw <= 100:
        return None
    return raw


def parse_glasses_volume(obj: object) -> int | None:
    """Return the lens volume level (0-100) from a ``glasses_volume_changed``
    control frame. See :func:`parse_glasses_brightness`."""
    if not isinstance(obj, dict):
        return None
    if obj.get("type") != "glasses_volume_changed":
        return None
    raw = obj.get("volume")
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    if not 0 <= raw <= 100:
        return None
    return raw


def _opt_str(value: object) -> str | None:
    """A non-empty string, else None (an absent or blank id is treated as None)."""
    return value if isinstance(value, str) and value else None


def _opt_int(value: object) -> int | None:
    """A plain int (not bool), else None. Booleans are ints in Python; reject them."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def parse_presentation_meta(obj: object) -> dict | None:
    """Surface the slide + presentation snapshot fields from a meta control frame.

    The per-connection ``meeting_meta`` snapshot carries the live meeting/deck
    identity, the slide cursor + its version, and the presentation mode + its
    version, so a fresh or reconnecting display sidecar bootstraps its
    teleprompter state authoritatively without waiting for the next change
    frame. Returned as a plain dict for the sidecar to adopt.

    Returns None unless the frame is a meta frame carrying an integer
    ``presentation_version`` (the field the server guarantees on the snapshot).
    A ``meeting_started`` frame does NOT carry it, so it never reaches here and
    can never clobber the presentation state with defaults; deck/slide fields
    may be absent (idle server), which read as None / 0.
    """
    if not isinstance(obj, dict):
        return None
    if obj.get("type") not in _META_EVENT_TYPES:
        return None
    version = _opt_int(obj.get("presentation_version"))
    if version is None:
        return None
    ssv = _opt_int(obj.get("slide_state_version"))
    return {
        "meeting_id": _opt_str(obj.get("meeting_id")),
        "deck_id": _opt_str(obj.get("deck_id")),
        "current_slide_index": _opt_int(obj.get("current_slide_index")),
        "slide_state_version": ssv if ssv is not None else 0,
        "presentation_mode": bool(obj.get("presentation_mode")),
        "presentation_version": version,
    }


def parse_slide_change(obj: object) -> dict | None:
    """Return the ``slide_change`` cursor move (meeting/deck-scoped), else None.

    Carries the meeting + deck it belongs to and the post-mutation
    ``slide_state_version`` so the sidecar can drop a foreign or out-of-order
    event. A frame missing the index or the version is malformed and ignored.
    """
    if not isinstance(obj, dict) or obj.get("type") != "slide_change":
        return None
    index = _opt_int(obj.get("slide_index"))
    ssv = _opt_int(obj.get("slide_state_version"))
    if index is None or ssv is None:
        return None
    return {
        "meeting_id": _opt_str(obj.get("meeting_id")),
        "deck_id": _opt_str(obj.get("deck_id")),
        "slide_index": index,
        "slide_state_version": ssv,
    }


def parse_slide_deck_changed(obj: object) -> dict | None:
    """Return the ``slide_deck_changed`` deck swap, else None.

    A deck activation resets the cursor to 0 and bumps the version; the event
    carries ``current_slide_index`` so a consumer adopts it rather than reusing
    the previous deck's cursor. A missing version is malformed and ignored; a
    missing cursor defaults to 0 (the reset).
    """
    if not isinstance(obj, dict) or obj.get("type") != "slide_deck_changed":
        return None
    ssv = _opt_int(obj.get("slide_state_version"))
    if ssv is None:
        return None
    cursor = _opt_int(obj.get("current_slide_index"))
    return {
        "meeting_id": _opt_str(obj.get("meeting_id")),
        "deck_id": _opt_str(obj.get("deck_id")),
        "slide_state_version": ssv,
        "current_slide_index": cursor if cursor is not None else 0,
    }


def parse_presentation_mode_changed(obj: object) -> dict | None:
    """Return the ``presentation_mode_changed`` toggle, else None.

    Carries the boolean mode, the monotonic ``version`` that supersedes an older
    toggle, and the ``meeting_id`` it was decided under (None with no live
    meeting). A missing version is malformed and ignored.
    """
    if not isinstance(obj, dict) or obj.get("type") != "presentation_mode_changed":
        return None
    version = _opt_int(obj.get("version"))
    if version is None:
        return None
    return {
        "meeting_id": _opt_str(obj.get("meeting_id")),
        "presentation_mode": bool(obj.get("presentation_mode")),
        "version": version,
    }


def parse_slide_notes_ready(obj: object) -> dict | None:
    """Return the ``slide_notes_ready`` invalidation signal, else None.

    Broadcast when speaker notes finish (re)extracting; the sidecar treats it as
    a cache-invalidate + refetch for the named deck. Carries the meeting + deck
    so a foreign signal can be ignored.
    """
    if not isinstance(obj, dict) or obj.get("type") != "slide_notes_ready":
        return None
    return {
        "meeting_id": _opt_str(obj.get("meeting_id")),
        "deck_id": _opt_str(obj.get("deck_id")),
    }


def place_bilingual(line: DisplayLine, pair: tuple[str, str]) -> tuple[str, str] | None:
    """Order ``(original_slot, translation_slot)`` so each language sits on a FIXED
    side, no matter which one was spoken.

    ``pair[0]`` always fills the lens ``original`` slot and ``pair[1]`` always the
    ``translation`` slot. So a ``pair[0]``-spoken line and a ``pair[1]``-spoken
    line both render with ``pair[0]`` on the same side, which is the whole point
    of Phase 2b (the sides used to swap with the speaker's language).

    Returns None when the line's two languages are not exactly this pair: an
    OPTIONAL fan-out translation to a third target (a listener requested a
    language outside the meeting pair) must never reach the lens, because it
    carries no ``pair`` text for one of the two fixed slots and would push the
    real pair off-screen. A malformed line (source == target, or an empty
    language) is dropped for the same reason.
    """
    a, b = _norm_lang(pair[0]), _norm_lang(pair[1])
    src = _norm_lang(line.source_language)
    tgt = _norm_lang(line.target_language)
    if src == tgt or {src, tgt} != {a, b}:
        return None
    # Exactly one of src/tgt is `a` (the other is `b`); route each text to its
    # fixed slot by which language it is in.
    text_a = line.original if src == a else line.translation
    text_b = line.original if src == b else line.translation
    return (text_a, text_b)
