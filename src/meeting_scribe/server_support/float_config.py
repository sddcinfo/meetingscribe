"""Persisted "float" overlay configuration.

The float is the always-on-top translation overlay: a Chrome Document
Picture-in-Picture window opened from ``/reader`` that shows only the live
transcript text above whatever app the presenter is running (PowerPoint, a
video call, a browser). The ``/reader`` page reads this config on load (and
re-reads it live) to drop its chrome (the header bar + pane labels +
borders), pick how many panes to show, set fonts/colors, and apply the font
scale.

The old downloadable Electron overlay was dropped (it needed a signed binary
to distribute). A few geometry/window keys it used (``float_x``, ``float_y``,
``float_always_on_top``, ``float_transparent``) are still validated here for
back-compat with an existing settings.json but are no longer surfaced in the
settings UI and are inert for the PiP float.

The operator edits this from the pop-out's Float settings panel. We
store it server-side (not localStorage) precisely because the operator
edits it in one browser while the overlay/reader runs on a different
machine; localStorage cannot bridge that gap.

Storage piggybacks on the existing settings.json override file via
``settings_store`` so we inherit its flock-safe write + mtime-cached
read for free; every key here is namespaced with a ``float_`` prefix.
"""

from __future__ import annotations

import re

from meeting_scribe.server_support.settings_store import (
    _load_settings_override,
    _save_settings_override,
)

# Persisted keys (top-level in settings.json, ``float_``-prefixed so
# they never collide with the audio/wan/hdmi keys living in the same
# file).
SETTINGS_FLOAT_OPACITY = "float_opacity"
SETTINGS_FLOAT_PANES = "float_panes"
SETTINGS_FLOAT_FONT_SCALE = "float_font_scale"
SETTINGS_FLOAT_WIDTH = "float_width"
SETTINGS_FLOAT_HEIGHT = "float_height"
SETTINGS_FLOAT_X = "float_x"
SETTINGS_FLOAT_Y = "float_y"
SETTINGS_FLOAT_ALWAYS_ON_TOP = "float_always_on_top"
SETTINGS_FLOAT_TRANSPARENT = "float_transparent"
SETTINGS_FLOAT_SHOW_CHROME = "float_show_chrome"
SETTINGS_FLOAT_TEXT_SCRIM = "float_text_scrim"
# Text appearance.
SETTINGS_FLOAT_TEXT_COLOR = "float_text_color"
SETTINGS_FLOAT_FONT_FAMILY = "float_font_family"
SETTINGS_FLOAT_FONT_WEIGHT = "float_font_weight"
SETTINGS_FLOAT_LINE_HEIGHT = "float_line_height"
SETTINGS_FLOAT_TEXT_ALIGN = "float_text_align"
SETTINGS_FLOAT_WRITING_MODE = "float_writing_mode"
SETTINGS_FLOAT_JA_FONT = "float_ja_font"
SETTINGS_FLOAT_PADDING = "float_padding"
# Readability over busy backgrounds.
SETTINGS_FLOAT_OUTLINE = "float_outline"
SETTINGS_FLOAT_OUTLINE_COLOR = "float_outline_color"
SETTINGS_FLOAT_OUTLINE_WIDTH = "float_outline_width"
SETTINGS_FLOAT_BG_MODE = "float_bg_mode"
SETTINGS_FLOAT_BG_COLOR = "float_bg_color"
SETTINGS_FLOAT_BG_OPACITY = "float_bg_opacity"
SETTINGS_FLOAT_BACKDROP_BLUR = "float_backdrop_blur"
SETTINGS_FLOAT_SHADOW_STRENGTH = "float_shadow_strength"

# Which transcript panes the float renders.
_VALID_PANES: frozenset[str] = frozenset({"both", "original", "translation"})
# Curated font-family keys; the reader maps each to a real stack in CSS, so a
# hand-edited settings.json can never inject an arbitrary font-family string.
_VALID_FONT_FAMILIES: frozenset[str] = frozenset({"system", "sans", "serif", "mono", "rounded"})
_VALID_FONT_WEIGHTS: frozenset[int] = frozenset({300, 400, 500, 600, 700, 800})
_VALID_TEXT_ALIGN: frozenset[str] = frozenset({"left", "center", "right"})
# Text flow direction. "horizontal" = the historical left-to-right, top-to-bottom
# layout. "vertical" = Japanese tategaki (top-to-bottom glyphs, columns advancing
# right-to-left); only engages for monolingual Japanese meetings, the reader decides.
# "auto" picks vertical for monolingual Japanese and horizontal for everything else.
_VALID_WRITING_MODE: frozenset[str] = frozenset({"auto", "horizontal", "vertical"})
# Japanese typeface family for .ja text. gothic = Noto Sans JP (clean, modern,
# the default); mincho = a serif/Mincho face that reads well in vertical tategaki.
# The reader maps each to a real font stack in CSS, so settings.json can never
# inject an arbitrary family.
_VALID_JA_FONT: frozenset[str] = frozenset({"gothic", "mincho"})
# none = transparent (text only); per_line = a subtitle pill behind each text
# run (best over busy photos); panel = a backdrop behind the whole float.
_VALID_BG_MODE: frozenset[str] = frozenset({"none", "per_line", "panel"})

# Defaults are tuned for the headline use case: a text-only caption column
# floating over the presenter's screen. Chrome off (nothing to click, by
# design); a faint scrim keeps text legible over a bright slide. Width/height
# default to a PORTRAIT (tall, narrow) PiP window - the float reads as a
# vertical caption strip, and panes stack vertically. These apply only when
# nothing was ever saved (no migration of an operator's existing geometry).
# x/y default to None (PiP auto-positions; inert, kept only for back-compat).
_DEFAULTS: dict = {
    SETTINGS_FLOAT_OPACITY: 0.92,
    SETTINGS_FLOAT_PANES: "both",
    SETTINGS_FLOAT_FONT_SCALE: 1.0,
    SETTINGS_FLOAT_WIDTH: 360,
    SETTINGS_FLOAT_HEIGHT: 680,
    SETTINGS_FLOAT_X: None,
    SETTINGS_FLOAT_Y: None,
    SETTINGS_FLOAT_ALWAYS_ON_TOP: True,
    SETTINGS_FLOAT_TRANSPARENT: True,
    SETTINGS_FLOAT_SHOW_CHROME: False,
    SETTINGS_FLOAT_TEXT_SCRIM: True,
    # New styling/readability knobs. Defaults reproduce today's look: white
    # text, system font, the legacy scrim shadow at strength 1.0, no outline,
    # no background. So an un-touched float looks exactly as it did before.
    SETTINGS_FLOAT_TEXT_COLOR: "#ffffff",
    SETTINGS_FLOAT_FONT_FAMILY: "system",
    SETTINGS_FLOAT_FONT_WEIGHT: 600,
    SETTINGS_FLOAT_LINE_HEIGHT: 1.3,
    SETTINGS_FLOAT_TEXT_ALIGN: "left",
    SETTINGS_FLOAT_WRITING_MODE: "auto",
    SETTINGS_FLOAT_JA_FONT: "gothic",
    SETTINGS_FLOAT_PADDING: 16,
    SETTINGS_FLOAT_OUTLINE: False,
    SETTINGS_FLOAT_OUTLINE_COLOR: "#000000",
    SETTINGS_FLOAT_OUTLINE_WIDTH: 2.0,
    SETTINGS_FLOAT_BG_MODE: "none",
    SETTINGS_FLOAT_BG_COLOR: "#000000",
    SETTINGS_FLOAT_BG_OPACITY: 0.55,
    SETTINGS_FLOAT_BACKDROP_BLUR: 0,
    SETTINGS_FLOAT_SHADOW_STRENGTH: 1.0,
}

# Defensive bounds. Width/height cover a thin caption strip up to a 4K
# panel; opacity stays above 0.1 so an operator can never persist a
# fully-invisible float they then cannot find to fix.
_OPACITY_MIN, _OPACITY_MAX = 0.1, 1.0
_FONT_SCALE_MIN, _FONT_SCALE_MAX = 0.5, 2.5
_WIDTH_MIN, _WIDTH_MAX = 200, 3840
_HEIGHT_MIN, _HEIGHT_MAX = 80, 2160
_COORD_MIN, _COORD_MAX = -10000, 10000


def _is_number(value: object) -> bool:
    """True for int/float but not bool (bool is an int subclass in Python)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _coerce_opacity(value: object) -> float | None:
    if not _is_number(value):
        return None
    v = float(value)
    if not (_OPACITY_MIN <= v <= _OPACITY_MAX):
        return None
    return round(v, 3)


def _coerce_font_scale(value: object) -> float | None:
    if not _is_number(value):
        return None
    v = float(value)
    if not (_FONT_SCALE_MIN <= v <= _FONT_SCALE_MAX):
        return None
    return round(v, 2)


def _coerce_panes(value: object) -> str | None:
    return value if isinstance(value, str) and value in _VALID_PANES else None


def _coerce_dim(value: object, lo: int, hi: int) -> int | None:
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    return value if lo <= value <= hi else None


def _coerce_coord(value: object) -> int | None:
    """A window coordinate, or ``None`` for "auto" (center/top)."""
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    return value if _COORD_MIN <= value <= _COORD_MAX else None


def _coerce_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


# Styling bounds.
_LINE_HEIGHT_MIN, _LINE_HEIGHT_MAX = 0.8, 3.0
_PADDING_MIN, _PADDING_MAX = 0, 200
_OUTLINE_WIDTH_MIN, _OUTLINE_WIDTH_MAX = 0.0, 6.0
_BG_OPACITY_MIN, _BG_OPACITY_MAX = 0.0, 1.0
_BLUR_MIN, _BLUR_MAX = 0, 40
_SHADOW_MIN, _SHADOW_MAX = 0.0, 3.0

# #RGB, #RRGGBB, #RRGGBBAA - the only color forms we store, so a value can
# only ever reach CSS as a literal hex color (never an arbitrary string).
_HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")


def _coerce_color(value: object) -> str | None:
    return value if isinstance(value, str) and _HEX_COLOR.match(value) else None


def _coerce_float_range(value: object, lo: float, hi: float, ndigits: int) -> float | None:
    if not _is_number(value):
        return None
    v = float(value)
    return round(v, ndigits) if lo <= v <= hi else None


def _coerce_enum(value: object, allowed: frozenset) -> object | None:
    return value if value in allowed else None


def _coerce_font_weight(value: object) -> int | None:
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    return value if value in _VALID_FONT_WEIGHTS else None


def effective_float_config() -> dict:
    """Resolve the live float config: persisted overrides over defaults.

    Every value is bounds-checked on the way out so a hand-edited or
    legacy settings.json can never feed an out-of-range value to the
    overlay window or the reader CSS. Out-of-range / wrong-type entries
    fall back to the default for that single key.
    """
    over = _load_settings_override() or {}
    cfg = dict(_DEFAULTS)

    opacity = _coerce_opacity(over.get(SETTINGS_FLOAT_OPACITY))
    if opacity is not None:
        cfg[SETTINGS_FLOAT_OPACITY] = opacity

    panes = _coerce_panes(over.get(SETTINGS_FLOAT_PANES))
    if panes is not None:
        cfg[SETTINGS_FLOAT_PANES] = panes

    font_scale = _coerce_font_scale(over.get(SETTINGS_FLOAT_FONT_SCALE))
    if font_scale is not None:
        cfg[SETTINGS_FLOAT_FONT_SCALE] = font_scale

    width = _coerce_dim(over.get(SETTINGS_FLOAT_WIDTH), _WIDTH_MIN, _WIDTH_MAX)
    if width is not None:
        cfg[SETTINGS_FLOAT_WIDTH] = width

    height = _coerce_dim(over.get(SETTINGS_FLOAT_HEIGHT), _HEIGHT_MIN, _HEIGHT_MAX)
    if height is not None:
        cfg[SETTINGS_FLOAT_HEIGHT] = height

    # x/y: a present-but-invalid value falls back to None (auto), same as
    # absent. Only a valid in-range int overrides.
    if SETTINGS_FLOAT_X in over:
        cfg[SETTINGS_FLOAT_X] = _coerce_coord(over.get(SETTINGS_FLOAT_X))
    if SETTINGS_FLOAT_Y in over:
        cfg[SETTINGS_FLOAT_Y] = _coerce_coord(over.get(SETTINGS_FLOAT_Y))

    for key in (
        SETTINGS_FLOAT_ALWAYS_ON_TOP,
        SETTINGS_FLOAT_TRANSPARENT,
        SETTINGS_FLOAT_SHOW_CHROME,
        SETTINGS_FLOAT_TEXT_SCRIM,
        SETTINGS_FLOAT_OUTLINE,
    ):
        b = _coerce_bool(over.get(key))
        if b is not None:
            cfg[key] = b

    # Styling/readability keys: each falls back to its default on an absent or
    # out-of-range value, via the same coercers the write path uses.
    _styling = {
        SETTINGS_FLOAT_TEXT_COLOR: _coerce_color,
        SETTINGS_FLOAT_OUTLINE_COLOR: _coerce_color,
        SETTINGS_FLOAT_BG_COLOR: _coerce_color,
        SETTINGS_FLOAT_FONT_FAMILY: lambda v: _coerce_enum(v, _VALID_FONT_FAMILIES),
        SETTINGS_FLOAT_TEXT_ALIGN: lambda v: _coerce_enum(v, _VALID_TEXT_ALIGN),
        SETTINGS_FLOAT_WRITING_MODE: lambda v: _coerce_enum(v, _VALID_WRITING_MODE),
        SETTINGS_FLOAT_JA_FONT: lambda v: _coerce_enum(v, _VALID_JA_FONT),
        SETTINGS_FLOAT_BG_MODE: lambda v: _coerce_enum(v, _VALID_BG_MODE),
        SETTINGS_FLOAT_FONT_WEIGHT: _coerce_font_weight,
        SETTINGS_FLOAT_LINE_HEIGHT: lambda v: _coerce_float_range(
            v, _LINE_HEIGHT_MIN, _LINE_HEIGHT_MAX, 2
        ),
        SETTINGS_FLOAT_PADDING: lambda v: _coerce_dim(v, _PADDING_MIN, _PADDING_MAX),
        SETTINGS_FLOAT_OUTLINE_WIDTH: lambda v: _coerce_float_range(
            v, _OUTLINE_WIDTH_MIN, _OUTLINE_WIDTH_MAX, 2
        ),
        SETTINGS_FLOAT_BG_OPACITY: lambda v: _coerce_float_range(
            v, _BG_OPACITY_MIN, _BG_OPACITY_MAX, 3
        ),
        SETTINGS_FLOAT_BACKDROP_BLUR: lambda v: _coerce_dim(v, _BLUR_MIN, _BLUR_MAX),
        SETTINGS_FLOAT_SHADOW_STRENGTH: lambda v: _coerce_float_range(
            v, _SHADOW_MIN, _SHADOW_MAX, 2
        ),
    }
    for key, coerce in _styling.items():
        val = coerce(over.get(key))
        if val is not None:
            cfg[key] = val

    return cfg


# Per-key coercers used by the admin write path. Each maps an incoming
# JSON value to a stored value, or raises ValueError if it is out of
# range / the wrong type. ``x``/``y`` accept ``None`` (auto).
def _validate_x(value: object) -> int | None:
    if value is None:
        return None
    coerced = _coerce_coord(value)
    if coerced is None:
        raise ValueError("x must be null or an int within +/-10000")
    return coerced


def _validate_y(value: object) -> int | None:
    if value is None:
        return None
    coerced = _coerce_coord(value)
    if coerced is None:
        raise ValueError("y must be null or an int within +/-10000")
    return coerced


_WRITE_VALIDATORS: dict = {
    SETTINGS_FLOAT_OPACITY: lambda v: _require(_coerce_opacity(v), "opacity must be 0.1..1.0"),
    SETTINGS_FLOAT_PANES: lambda v: _require(
        _coerce_panes(v), "panes must be one of both|original|translation"
    ),
    SETTINGS_FLOAT_FONT_SCALE: lambda v: _require(
        _coerce_font_scale(v), "font_scale must be 0.5..2.5"
    ),
    SETTINGS_FLOAT_WIDTH: lambda v: _require(
        _coerce_dim(v, _WIDTH_MIN, _WIDTH_MAX), "width must be 200..3840"
    ),
    SETTINGS_FLOAT_HEIGHT: lambda v: _require(
        _coerce_dim(v, _HEIGHT_MIN, _HEIGHT_MAX), "height must be 80..2160"
    ),
    SETTINGS_FLOAT_X: _validate_x,
    SETTINGS_FLOAT_Y: _validate_y,
    SETTINGS_FLOAT_ALWAYS_ON_TOP: lambda v: _require(_coerce_bool(v), "always_on_top must be bool"),
    SETTINGS_FLOAT_TRANSPARENT: lambda v: _require(_coerce_bool(v), "transparent must be bool"),
    SETTINGS_FLOAT_SHOW_CHROME: lambda v: _require(_coerce_bool(v), "show_chrome must be bool"),
    SETTINGS_FLOAT_TEXT_SCRIM: lambda v: _require(_coerce_bool(v), "text_scrim must be bool"),
    SETTINGS_FLOAT_TEXT_COLOR: lambda v: _require(
        _coerce_color(v), "text_color must be a hex color"
    ),
    SETTINGS_FLOAT_FONT_FAMILY: lambda v: _require(
        _coerce_enum(v, _VALID_FONT_FAMILIES),
        "font_family must be one of system|sans|serif|mono|rounded",
    ),
    SETTINGS_FLOAT_FONT_WEIGHT: lambda v: _require(
        _coerce_font_weight(v), "font_weight must be one of 300..800 (in 100s)"
    ),
    SETTINGS_FLOAT_LINE_HEIGHT: lambda v: _require(
        _coerce_float_range(v, _LINE_HEIGHT_MIN, _LINE_HEIGHT_MAX, 2),
        "line_height must be 0.8..3.0",
    ),
    SETTINGS_FLOAT_TEXT_ALIGN: lambda v: _require(
        _coerce_enum(v, _VALID_TEXT_ALIGN), "text_align must be left|center|right"
    ),
    SETTINGS_FLOAT_WRITING_MODE: lambda v: _require(
        _coerce_enum(v, _VALID_WRITING_MODE), "writing_mode must be auto|horizontal|vertical"
    ),
    SETTINGS_FLOAT_JA_FONT: lambda v: _require(
        _coerce_enum(v, _VALID_JA_FONT), "ja_font must be gothic|mincho"
    ),
    SETTINGS_FLOAT_PADDING: lambda v: _require(
        _coerce_dim(v, _PADDING_MIN, _PADDING_MAX), "padding must be 0..200"
    ),
    SETTINGS_FLOAT_OUTLINE: lambda v: _require(_coerce_bool(v), "outline must be bool"),
    SETTINGS_FLOAT_OUTLINE_COLOR: lambda v: _require(
        _coerce_color(v), "outline_color must be a hex color"
    ),
    SETTINGS_FLOAT_OUTLINE_WIDTH: lambda v: _require(
        _coerce_float_range(v, _OUTLINE_WIDTH_MIN, _OUTLINE_WIDTH_MAX, 2),
        "outline_width must be 0.0..6.0",
    ),
    SETTINGS_FLOAT_BG_MODE: lambda v: _require(
        _coerce_enum(v, _VALID_BG_MODE), "bg_mode must be none|per_line|panel"
    ),
    SETTINGS_FLOAT_BG_COLOR: lambda v: _require(_coerce_color(v), "bg_color must be a hex color"),
    SETTINGS_FLOAT_BG_OPACITY: lambda v: _require(
        _coerce_float_range(v, _BG_OPACITY_MIN, _BG_OPACITY_MAX, 3), "bg_opacity must be 0.0..1.0"
    ),
    SETTINGS_FLOAT_BACKDROP_BLUR: lambda v: _require(
        _coerce_dim(v, _BLUR_MIN, _BLUR_MAX), "backdrop_blur must be 0..40"
    ),
    SETTINGS_FLOAT_SHADOW_STRENGTH: lambda v: _require(
        _coerce_float_range(v, _SHADOW_MIN, _SHADOW_MAX, 2), "shadow_strength must be 0.0..3.0"
    ),
}


def _require(value, message: str):
    """Raise ValueError(message) when a coercer returned None (rejected)."""
    if value is None:
        raise ValueError(message)
    return value


def save_float_config(updates: dict) -> dict:
    """Validate + persist a partial float-config update.

    Only known keys are accepted; an unknown key raises ValueError so a
    typo never silently no-ops. Each value is bounds-checked by the same
    coercers the read path uses. Returns the full effective config after
    the merge so the caller can echo it back to the client.

    Raises ValueError on any invalid key or value (the route maps that
    to a 400).
    """
    if not isinstance(updates, dict):
        raise ValueError("float config update must be an object")
    if not updates:
        raise ValueError("no float config fields supplied")

    cleaned: dict = {}
    for key, raw in updates.items():
        validator = _WRITE_VALIDATORS.get(key)
        if validator is None:
            raise ValueError(f"unknown float config field: {key!r}")
        # x/y validators legitimately return None (auto); others never do.
        cleaned[key] = validator(raw)

    _save_settings_override(cleaned)
    return effective_float_config()
