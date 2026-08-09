"""1a: language-code normalization so casing / region drift never drops a caption.

The incident: a view event whose ``language`` was ``"EN"`` or ``"en-US"`` never
matched the lowercased, region-stripped meeting pair, so ``place_bilingual``
returned None and the line was dropped BEFORE the writer, leaving
``last_delivered_ts`` null while lens frames kept capturing. These prove the raw
codes are folded to the pair's own form on both the ``to_display_line`` build and
the ``place_bilingual`` comparison, and that an empty/absent language still drops
(it genuinely cannot be placed).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

from pb_helpers import meta_event, view_event

from sovereignsight_hub.config import DisplaySidecarConfig
from sovereignsight_hub.display_sidecar import DisplaySidecar
from sovereignsight_hub.models import DisplayLine, place_bilingual, to_display_line
from sovereignsight_hub.translate_writer import FakeTranslateWriter


async def make_source(items: list) -> AsyncIterator[str]:
    for it in items:
        if isinstance(it, (int, float)):
            await asyncio.sleep(it)
            continue
        yield it


def _line(source_language: str, target_language: str = "ja") -> DisplayLine:
    return DisplayLine(
        segment_id="s1",
        revision=0,
        original="hello",
        translation="こんにちは",
        target_language=target_language,
        source_language=source_language,
    )


def test_to_display_line_normalizes_both_language_codes():
    raw = json.loads(
        view_event(
            "s1", 0, True, "hello", "done", "こんにちは", target_language="JA", language="en-US"
        )
    )
    line = to_display_line(raw)
    assert line.source_language == "en"
    assert line.target_language == "ja"


def test_place_bilingual_places_upper_and_region_tagged_source():
    # "EN", "en-US", "en" all place against the lowercased ("en", "ja") pair.
    for spoken in ("EN", "en-US", "en_US", "en"):
        placed = place_bilingual(_line(spoken), ("en", "ja"))
        assert placed == ("hello", "こんにちは"), spoken


def test_place_bilingual_normalizes_the_pair_codes_too():
    # A pair reported in upper case still matches a normalized line.
    assert place_bilingual(_line("en"), ("EN", "JA")) == ("hello", "こんにちは")


def test_place_bilingual_drops_empty_source_language():
    # Empty/absent language cannot be placed: it stays a drop (returns None).
    assert place_bilingual(_line("", "ja"), ("en", "ja")) is None


async def test_sidecar_delivers_uppercase_source_against_lowercase_pair():
    """The exact incident repro end-to-end: an ``"EN"`` event against an
    ``("en", "ja")`` meeting pair reaches the writer instead of being dropped."""
    cfg = DisplaySidecarConfig(queue_maxsize=32, catchup_idle_s=0.05)
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer)
    await writer.open()

    items = [
        0.1,  # go straight to live
        meta_event(["en", "ja"]),
        view_event(
            "s1", 0, True, "hello", "done", "こんにちは", target_language="JA", language="EN"
        ),
    ]
    await sidecar.run_once(make_source(items), drain=True)

    delivered = [(line.original, line.translation) for line in writer.sent]
    assert delivered == [("hello", "こんにちは")]
    assert sidecar.filtered_nonpair == 0
