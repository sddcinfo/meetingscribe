#!/usr/bin/env python3
"""Maintainer-only refresh tool for the professionalism wordlists.

This is NOT run in CI or at runtime. CI and the running server read only the
curated, committed files under ``src/meeting_scribe/content_data/wordlists/``.
This script regenerates those curated files from a pinned upstream snapshot so
the curation is reproducible and reviewable in git.

Upstream: LDNOOBW_V2 (the maintained continuation of the unmaintained
Shutterstock "List of Dirty, Naughty, Obscene and Otherwise Bad Words").
License: CC0-1.0 (public domain dedication, no attribution obligation). We pin
the upstream commit SHA and the sha256 of each downloaded file and verify both
before curating, so a refresh cannot silently pull changed content.

Usage:
    # fetch from the pinned commit, verify hashes, regenerate curated lists
    mise exec -- python scripts/build_wordlists.py

    # curate from a local cache of the raw files instead of the network
    mise exec -- python scripts/build_wordlists.py --cache-dir /path/with/en.txt,ja.txt
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import urllib.request
from pathlib import Path

REPO = "LDNOOBWV2/List-of-Dirty-Naughty-Obscene-and-Otherwise-Bad-Words_V2"
COMMIT_SHA = "e2f7430cde6fcc755eca7243d5cf46fc0766ff29"
RAW = f"https://raw.githubusercontent.com/{REPO}/{COMMIT_SHA}/data"

# sha256 of the raw upstream files at COMMIT_SHA. A mismatch aborts the refresh.
UPSTREAM_SHA256 = {
    "en.txt": "49fe4672510350b1756b3fdf5c69db41625a41f3ba48740d2b9100c2d49c9d36",
    "ja.txt": "6438691083ed13e24d4475150279eb34100559f5afc66b1078d964883632487b",
}

OUT_DIR = (
    Path(__file__).resolve().parent.parent / "src" / "meeting_scribe" / "content_data" / "wordlists"
)

# Tokens to NEVER redact even though upstream lists them. Whole-word matching
# already prevents substring hits (ambassador, assessment, passes), so this set
# only protects standalone collisions:
#   - our own tooling / technical homographs (git, kill, a master/slave pair),
#   - common personal and family names that appear in business settings,
#   - identity and orientation terms, which must never be auto-redacted.
# Mild interjections (damn, hell, crap, ...) are intentionally NOT allowlisted:
# the user asked for an aggressive corporate filter, so those stay redacted.
ALLOWLIST = sorted(
    {
        # tooling / technical homographs
        "git",
        "kill",
        "killed",
        "kills",
        "slave",
        "slaves",
        "master",
        "masters",
        "stroke",
        "strokes",
        "screw",
        "screws",
        "screwed",
        "erect",
        "erected",
        "abort",
        "aborted",
        "execute",
        "executed",
        "execution",
        "dummy",
        "dongle",
        "knob",
        "knobs",
        "bass",
        "crack",
        "cracked",
        "cracking",
        # names / surnames common in business
        "cox",
        "wang",
        "willy",
        "dick",
        "randy",
        "dong",
        "hoare",
        "bender",
        "johnson",
        "dixon",
        "hancock",
        "weiner",
        # identity / orientation, never auto-redact
        "gay",
        "lesbian",
        "homosexual",
        "bisexual",
        "heterosexual",
        "transgender",
        "transsexual",
        "queer",
        "trans",
        "intersex",
    }
)

# Critical Japanese terms in real script (kanji/kana). The upstream ja.txt is
# mostly romaji and our ASR emits kanji/kana, so we seed the high-signal terms
# we specifically care about here. ``性的`` (sexual) is the term that triggered
# this work; it is a homophone of ``静的`` (static) but the literal word must
# not reach output regardless.
JA_EXTRA = [
    "性的",
    "セックス",
    "ポルノ",
    "強姦",
    "売春",
    "童貞",
    "陰茎",
    "陰部",
    "性器",
]


def _has_kana_or_kanji(s: str) -> bool:
    for ch in s:
        o = ord(ch)
        if 0x3040 <= o <= 0x30FF or 0x4E00 <= o <= 0x9FFF:
            return True
    return False


def _load_raw(name: str, cache_dir: Path | None) -> bytes:
    if cache_dir is not None:
        return (cache_dir / name).read_bytes()
    with urllib.request.urlopen(f"{RAW}/{name}") as resp:  # noqa: S310 (pinned host)
        return resp.read()


def _verify(name: str, data: bytes) -> None:
    got = hashlib.sha256(data).hexdigest()
    want = UPSTREAM_SHA256[name]
    if got != want:
        raise SystemExit(
            f"sha256 mismatch for {name}: got {got}, pinned {want}. "
            "Upstream changed; review before refreshing."
        )


def curate_en(raw: str) -> list[str]:
    keep: set[str] = set()
    for line in raw.splitlines():
        tok = line.strip().lower()
        if len(tok) < 3 or not tok.isalpha() or not tok.isascii():
            continue  # drop globs, leetspeak, spaced and multi-word entries
        if tok in ALLOWLIST:
            continue
        keep.add(tok)
    return sorted(keep)


def curate_ja(raw: str) -> list[str]:
    keep: set[str] = set(JA_EXTRA)
    for line in raw.splitlines():
        tok = line.strip()
        if tok and _has_kana_or_kanji(tok):
            keep.add(tok)  # keep only real-script entries, drop romaji rows
    return sorted(keep)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache-dir", type=Path, default=None, help="read en.txt/ja.txt locally")
    args = ap.parse_args()

    en_raw = _load_raw("en.txt", args.cache_dir)
    ja_raw = _load_raw("ja.txt", args.cache_dir)
    _verify("en.txt", en_raw)
    _verify("ja.txt", ja_raw)

    en = curate_en(en_raw.decode("utf-8"))
    ja = curate_ja(ja_raw.decode("utf-8"))

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "inappropriate_en.txt").write_text("\n".join(en) + "\n", encoding="utf-8")
    (OUT_DIR / "inappropriate_ja.txt").write_text("\n".join(ja) + "\n", encoding="utf-8")
    (OUT_DIR / "corporate_allowlist.txt").write_text("\n".join(ALLOWLIST) + "\n", encoding="utf-8")

    sources = f"""# Wordlist sources and provenance

The redaction filter (`meeting_scribe.content_filter`) reads only the curated,
committed files in this directory. They are regenerated by the maintainer-only
`scripts/build_wordlists.py`, which is never run in CI or at runtime.

## Upstream

- Project: LDNOOBW_V2, the maintained continuation of the (unmaintained)
  Shutterstock "List of Dirty, Naughty, Obscene and Otherwise Bad Words".
- Repo: https://github.com/{REPO}
- Pinned commit: `{COMMIT_SHA}`
- License: CC0-1.0 (public domain dedication; no attribution required). Recorded
  here for provenance hygiene only.

### Pinned file hashes (verified before curation)

| file | sha256 |
| ---- | ------ |
| data/en.txt | `{UPSTREAM_SHA256["en.txt"]}` |
| data/ja.txt | `{UPSTREAM_SHA256["ja.txt"]}` |

## Curation rules (see build_wordlists.py)

- English: keep lowercase ASCII alphabetic tokens of length >= 3; drop glob,
  leetspeak, spaced and multi-word entries; subtract `corporate_allowlist.txt`.
- Japanese: upstream `ja.txt` is mostly romaji, which does not match our
  kanji/kana ASR output, so we keep only real-script (kana/kanji) rows and seed
  the high-signal terms we specifically care about (including `性的`).
- Allowlist: whole-word matching already prevents substring hits, so the
  allowlist only protects standalone collisions (our tooling words like `git`
  and `kill`, common business names, and identity/orientation terms which must
  never be auto-redacted). Mild interjections are intentionally left in.

## Counts (current)

- inappropriate_en.txt: {len(en)} terms
- inappropriate_ja.txt: {len(ja)} terms
- corporate_allowlist.txt: {len(ALLOWLIST)} terms
"""
    (OUT_DIR / "SOURCES.md").write_text(sources, encoding="utf-8")

    print(f"en={len(en)} ja={len(ja)} allowlist={len(ALLOWLIST)} -> {OUT_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
