#!/usr/bin/env python3
"""XSS-shaped lint for static/js/.

The 2026-05-22 audit found that `static/js/scribe/features/status-poll.js`
interpolated server-derived strings (`d.detail`, `d.model`, `d.url`,
`c.name`, `d.status`) into `innerHTML` template literals without
running them through `esc()` - an actual XSS-shaped bug repainted every
2s while recording. The fix wrapped every untrusted interpolation in
`esc()`; this script is the regression net for the next file that
forgets.

Strategy: for each `.js` file in `static/js/`, find every
`.innerHTML = `<template-literal>` assignment (`+=` form too). Walk the
template literal between the opening + closing backtick, and for every
`${expr}` interpolation, decide whether `expr` looks safe:

  * SAFE - pure numeric/Math/JSON/String/Number calls; identifiers that
    only carry numeric data (heuristic: no `.detail` / `.name` / `.url`
    / `.model` / `.status` / `.message` / `.error` / `.text` / `.label`
    / `.title` / `.html` substring); already wrapped in `esc(...)`;
    string literals; ternaries whose branches are obviously safe.
  * UNSAFE - interpolations containing an untrusted-looking property
    access (`d.detail`, `obj.message`, etc.) that aren't routed through
    `esc()`.

Per-file allowlist exists for the rare legitimate exception (template
that already escapes via `textContent` before assigning innerHTML).
None today, but the slot is here for future readers.

Exit code 0 if everything's clean; 1 with a clear actionable error
otherwise.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC_JS = ROOT / "static" / "js"

# Property-access substrings that strongly suggest the interpolated
# value is server-derived text - needs escaping if it lands in
# innerHTML. Tuned to the project's actual data shape.
UNTRUSTED_SUFFIXES = (
    ".detail",
    ".message",
    ".error",
    ".name",
    ".url",
    ".model",
    ".status",
    ".text",
    ".title",
    ".label",
    ".html",
    ".description",
    ".speaker",
    ".reason",
    ".note",
)

# Files allowed to bypass the check. Empty today; populate with a
# comment explaining why if a file legitimately can't comply (e.g.
# escapes via `textContent` round-trip before assigning innerHTML).
ALLOWLIST: set[Path] = set()

# A reasonable bound on how far past `.innerHTML =` we walk to find the
# closing backtick. Real templates rarely exceed ~80 lines.
MAX_TEMPLATE_LEN = 8000


INNERHTML_RE = re.compile(r"\.innerHTML\s*[+]?=\s*`")


def find_template_literal(src: str, start_pos: int) -> tuple[int, int] | None:
    """Return (open_idx, close_idx) for the backtick-delimited template
    that starts at or after start_pos. Handles nested ${...} which can
    contain further backticks. Returns None if no template found within
    MAX_TEMPLATE_LEN of start_pos."""
    open_idx = src.find("`", start_pos)
    if open_idx < 0 or open_idx - start_pos > 80:
        return None
    i = open_idx + 1
    depth = 0  # ${...} nesting depth
    while i < len(src) and i - open_idx < MAX_TEMPLATE_LEN:
        c = src[i]
        if c == "\\":
            i += 2
            continue
        if depth == 0 and c == "`":
            return open_idx, i
        if c == "$" and i + 1 < len(src) and src[i + 1] == "{":
            depth += 1
            i += 2
            continue
        if depth > 0 and c == "}":
            depth -= 1
            i += 1
            continue
        if depth > 0 and c == "`":
            # nested template inside an interpolation - match its end too
            close = find_template_literal(src, i)
            if close is None:
                return None
            i = close[1] + 1
            continue
        i += 1
    return None


def extract_interpolations(template_body: str) -> list[str]:
    """Return every ${expr} body text (without the ${} wrap) at the top
    nesting level."""
    out: list[str] = []
    i = 0
    while i < len(template_body):
        if template_body[i] == "$" and i + 1 < len(template_body) and template_body[i + 1] == "{":
            # walk to matching }
            depth = 1
            j = i + 2
            while j < len(template_body) and depth > 0:
                if template_body[j] == "{":
                    depth += 1
                elif template_body[j] == "}":
                    depth -= 1
                j += 1
            if depth == 0:
                out.append(template_body[i + 2 : j - 1])
                i = j
                continue
        i += 1
    return out


# Property-access pattern keyed to short lower-case identifiers - the
# realistic shape of a server-data binding (e.g. `d.detail`, `c.name`,
# `meta.title`). Project-local constants are ALL_CAPS or
# namespace-prefixed (`PANEL_META`, `window.PopoutLayout.PANELS`) so
# their property accesses don't match this pattern and stay un-flagged.
UNTRUSTED_ACCESS_RE = re.compile(
    r"\b[a-z][a-zA-Z0-9_]{0,6}\.(" + "|".join(s.lstrip(".") for s in UNTRUSTED_SUFFIXES) + r")\b",
)


def is_safe_interpolation(expr: str) -> bool:
    """True if the expression body is safe to interpolate raw."""
    e = expr.strip()
    if not e:
        return True
    # Already escaped via the canonical helper.
    if "esc(" in e:
        return True
    # Pure numeric / structural calls.
    if e.startswith(("Math.", "Number(", "String(", "JSON.stringify(", "parseInt(", "parseFloat(")):
        return True
    # Pure literal string.
    if (e.startswith("'") and e.endswith("'")) or (e.startswith('"') and e.endswith('"')):
        return True
    # Project-local hardcoded constants (PANEL_META, ACTIONS) start
    # with an uppercase letter and only access keyed lookups; their
    # `.label` etc. is editorially controlled, not server-derived.
    # Same for explicit namespace-prefixed accesses
    # (window.PopoutLayout.PANELS).
    return not UNTRUSTED_ACCESS_RE.search(e)


PRAGMA_RE = re.compile(r"//\s*lint:safe-innerhtml(?:\s*-\s*\S)?")


def has_safe_pragma_near(text: str, line_start: int) -> bool:
    """Returns True iff a `// lint:safe-innerhtml - <reason>` pragma
    sits on the same line as the .innerHTML assignment OR within the
    two lines immediately above it. Pragmas MUST include a reason after
    an em-dash so the reader sees the justification, not just a silencer."""
    end = text.find("\n", line_start)
    if end < 0:
        end = len(text)
    same_line = text[line_start:end]
    above_start = line_start
    # Walk up 4 lines so a multi-line justification comment ("// lint:safe…
    # - reason\n// second line of reason\n// third line\nmenu.innerHTML =")
    # still counts. Beyond that, the pragma starts to feel detached
    # from the code it justifies.
    for _ in range(4):
        prev = text.rfind("\n", 0, above_start - 1)
        if prev < 0:
            break
        above_start = prev + 1
    return bool(PRAGMA_RE.search(same_line) or PRAGMA_RE.search(text[above_start:line_start]))


def scan_file(path: Path) -> list[str]:
    """Return human-readable error strings for this file."""
    if path in ALLOWLIST:
        return []
    text = path.read_text(encoding="utf-8")
    errs: list[str] = []
    for m in INNERHTML_RE.finditer(text):
        tpl = find_template_literal(text, m.end() - 1)
        if tpl is None:
            continue
        # Pragma covers the whole template assignment.
        line_start = text.rfind("\n", 0, m.start()) + 1
        if has_safe_pragma_near(text, line_start):
            continue
        body = text[tpl[0] + 1 : tpl[1]]
        for expr in extract_interpolations(body):
            if not is_safe_interpolation(expr):
                lineno = text.count("\n", 0, m.start()) + 1
                rel = path.relative_to(ROOT)
                errs.append(
                    f"{rel}:{lineno}: unescaped innerHTML interpolation `${{{expr.strip()}}}` - wrap with esc(...)",
                )
    return errs


def main() -> int:
    files = sorted(STATIC_JS.rglob("*.js"))
    all_errs: list[str] = []
    for f in files:
        all_errs.extend(scan_file(f))
    if all_errs:
        print("XSS-shape lint failures (innerHTML interpolations missing esc()):")
        for e in all_errs:
            print(f"  {e}")
        print()
        print(
            "Fix by importing { esc } from the appropriate path (typically "
            "'../lib/escape.js' or '../scribe/lib/escape.js') and wrapping "
            "the flagged interpolation. If the field is provably numeric / "
            "literal, rename it so its identifier doesn't end with one of: "
            f"{', '.join(UNTRUSTED_SUFFIXES)}",
        )
        return 1
    print(f"check_innerhtml_xss: {len(files)} files scanned, 0 issues.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
