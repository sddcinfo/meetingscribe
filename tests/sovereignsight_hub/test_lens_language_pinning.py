"""Phase 2b: each language is pinned to a FIXED lens slot, never swapping sides.

The lens shows a bilingual line with the original text in one slot and its
translation in the other. Before Phase 2b the slots followed the SPEAKER: a
Japanese utterance rendered JA|EN and an English utterance rendered EN|JA, so
the two columns swapped every time the speaker's language flipped. Here we prove
that with the meeting's language pair known, language A always sits on one side
and language B on the other, for BOTH directions, for ANY pair (not just EN/JA),
that an optional fan-out to a third language never reaches the lens, and that a
mid-meeting pair change re-pins the sides.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

from pb_helpers import meta_event, view_event

from sovereignsight_hub.config import DisplaySidecarConfig
from sovereignsight_hub.display_sidecar import DisplaySidecar
from sovereignsight_hub.models import DisplayLine, parse_language_pair, place_bilingual
from sovereignsight_hub.translate_writer import FakeTranslateWriter, InmoTranslateWriter


async def make_source(items: list) -> AsyncIterator[str]:
    """Yield str items; a float item is an idle gap (await sleep, no yield)."""
    for it in items:
        if isinstance(it, (int, float)):
            await asyncio.sleep(it)
            continue
        yield it


def _line(seg, *, original, translation, source_language, target_language) -> DisplayLine:
    return DisplayLine(
        segment_id=seg,
        revision=0,
        original=original,
        translation=translation,
        target_language=target_language,
        source_language=source_language,
    )


# ── pure placement + pair parsing ───────────────────────────────────────────


def test_place_bilingual_pins_sides_regardless_of_who_spoke():
    pair = ("es", "fr")
    # es spoken (es -> fr): original is es, translation is fr.
    es_spoken = _line(
        "s1", original="A-es", translation="B-fr", source_language="es", target_language="fr"
    )
    # fr spoken (fr -> es): original is fr, translation is es. Sides must NOT swap.
    fr_spoken = _line(
        "s2", original="B2-fr", translation="A2-es", source_language="fr", target_language="es"
    )
    # pair[0]=es always in the original slot, pair[1]=fr always in the translation slot.
    assert place_bilingual(es_spoken, pair) == ("A-es", "B-fr")
    assert place_bilingual(fr_spoken, pair) == ("A2-es", "B2-fr")


def test_place_bilingual_drops_out_of_pair_optional_target():
    # A listener asked for German; source is in the pair but the target is not.
    optional = _line(
        "s1", original="hello", translation="hallo", source_language="en", target_language="de"
    )
    assert place_bilingual(optional, ("en", "ja")) is None


def test_place_bilingual_drops_malformed_same_language_line():
    same = _line("s1", original="x", translation="y", source_language="en", target_language="en")
    assert place_bilingual(same, ("en", "ja")) is None


def test_parse_language_pair_from_started_and_changed_frames():
    started = json.loads(meta_event(["EN", "ja"]))
    changed = json.loads(meta_event(["es", "fr"], changed=True))
    # Codes are lowercased to match the server's own normalization.
    assert parse_language_pair(started) == ("en", "ja")
    assert parse_language_pair(changed) == ("es", "fr")


def test_parse_language_pair_ignores_monolingual_and_transcript():
    monolingual = json.loads(meta_event(["en"]))
    transcript = json.loads(view_event("s1", 0, True, "hi", "done", "A"))
    assert parse_language_pair(monolingual) is None
    assert parse_language_pair(transcript) is None


# ── end-to-end through the sidecar (view stream -> fake lens writer) ─────────


async def test_sidecar_pins_a_non_en_ja_pair_on_fixed_sides():
    """A Spanish<->French meeting: es always on the original slot, fr on the
    translation slot, for both directions. Proves nothing is hardcoded to EN/JA.
    """
    cfg = DisplaySidecarConfig(queue_maxsize=32, catchup_idle_s=0.05)
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer)
    await writer.open()

    items = [
        0.1,  # no backlog: go straight to live
        meta_event(["es", "fr"]),  # meeting pair: es -> original slot, fr -> translation slot
        view_event("s1", 0, True, "hola", "done", "bonjour", target_language="fr", language="es"),
        view_event("s2", 0, True, "salut", "done", "hola2", target_language="es", language="fr"),
    ]
    await sidecar.run_once(make_source(items), drain=True)

    delivered = [(line.original, line.translation) for line in writer.sent]
    # s2 was spoken in French; es text ("hola2") still lands on the original slot.
    assert delivered == [("hola", "bonjour"), ("hola2", "salut")]
    assert writer.language_pairs == [("es", "fr")]
    assert sidecar.filtered_nonpair == 0


async def test_sidecar_filters_out_of_pair_optional_target():
    cfg = DisplaySidecarConfig(queue_maxsize=32, catchup_idle_s=0.05)
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer)
    await writer.open()

    items = [
        0.1,
        meta_event(["en", "ja"]),
        # Baseline en->ja for this segment.
        view_event(
            "s1", 0, True, "hello", "done", "こんにちは", target_language="ja", language="en"
        ),
        # Same segment fanned out to an optional third language (de); must not reach the lens.
        view_event("s1", 0, True, "hello", "done", "hallo", target_language="de", language="en"),
    ]
    await sidecar.run_once(make_source(items), drain=True)

    delivered = [(line.original, line.translation) for line in writer.sent]
    assert delivered == [("hello", "こんにちは")]
    assert sidecar.filtered_nonpair == 1


async def test_mid_meeting_pair_change_reslots_and_reissues_setting():
    cfg = DisplaySidecarConfig(queue_maxsize=32, catchup_idle_s=0.05)
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer)
    await writer.open()

    items = [
        0.1,
        meta_event(["es", "fr"]),
        view_event("s1", 0, True, "hola", "done", "bonjour", target_language="fr", language="es"),
        meta_event(["de", "en"], changed=True),  # admin switches the pair mid-meeting
        view_event("s2", 0, True, "hallo", "done", "hello", target_language="en", language="de"),
        view_event("s3", 0, True, "hi", "done", "hallo3", target_language="de", language="en"),
    ]
    await sidecar.run_once(make_source(items), drain=True)

    delivered = [(line.original, line.translation) for line in writer.sent]
    # After the change de -> original slot, en -> translation slot, both directions.
    assert delivered == [("hola", "bonjour"), ("hallo", "hello"), ("hallo3", "hi")]
    assert writer.language_pairs == [("es", "fr"), ("de", "en")]


async def test_same_pair_reordered_does_not_swap_sides():
    """Re-announcing the same two languages in the other order is a no-op: the
    sides stay put and the ch5 setting is not needlessly reissued."""
    cfg = DisplaySidecarConfig(queue_maxsize=32, catchup_idle_s=0.05)
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer)
    await writer.open()

    items = [
        0.1,
        meta_event(["en", "ja"]),
        view_event(
            "s1", 0, True, "hello", "done", "こんにちは", target_language="ja", language="en"
        ),
        meta_event(["ja", "en"], changed=True),  # same two languages, reordered
        view_event("s2", 0, True, "yo", "done", "やあ", target_language="ja", language="en"),
    ]
    await sidecar.run_once(make_source(items), drain=True)

    delivered = [(line.original, line.translation) for line in writer.sent]
    assert delivered == [("hello", "こんにちは"), ("yo", "やあ")]  # en stays on the original slot
    assert writer.language_pairs == [("en", "ja")]  # the reorder never reconfigured the writer


# ── writer: the ch5 translation_setting reissue rides the serialized send ────


class _FakeSession:
    def __init__(self) -> None:
        self.payloads: list[bytes] = []

    def send_payload(self, payload: bytes) -> None:
        self.payloads.append(payload)

    def close(self) -> None:
        pass


async def test_inmo_writer_reissues_translation_setting_on_pair_change():
    writer = InmoTranslateWriter(
        mac="00:11:22:33:44:55", source_language="en", target_language="ja"
    )
    session = _FakeSession()
    writer._session = session  # bypass the Bluetooth open()

    await writer.send(
        _line(
            "s1",
            original="hello",
            translation="こんにちは",
            source_language="en",
            target_language="ja",
        )
    )
    assert len(session.payloads) == 1  # just the text line, no reissue while the pair is unchanged

    writer.set_language_pair("es", "fr")
    await writer.send(
        _line(
            "s2", original="hola", translation="bonjour", source_language="es", target_language="fr"
        )
    )
    # A translation_setting reissue precedes the next text line, carrying the new pair codes.
    assert len(session.payloads) == 3
    assert b"es" in session.payloads[1] and b"fr" in session.payloads[1]
    assert writer.sends_ok == 2
