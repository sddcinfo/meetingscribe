"""Slide-convert isolation/scheduling tests (split from test_slides_convert.py
to keep both files under the size ceiling). Self-contained - these classes use
only built-in fixtures (tmp_path, monkeypatch)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

# Skip entire module if python-pptx is not installed
pptx = pytest.importorskip("pptx")

from meeting_scribe.slides.job import (
    EXPRESS_BATCH_SCHEDULE,
    EXPRESS_BATCH_STEADY,
    express_batch_threshold,
)


class TestExpressBatchSchedule:
    """Size-adaptive batching gives the user an early first-paint: the
    first three batches flush at 1, 2, 3 slides respectively, then
    steady-state flushes at 6. Protects the UX fix for the "all or
    nothing at 6 slides" complaint.
    """

    def test_schedule_starts_small_then_steady(self) -> None:
        assert EXPRESS_BATCH_SCHEDULE == (1, 2, 3)
        assert EXPRESS_BATCH_STEADY == 6

    def test_threshold_per_batch_index(self) -> None:
        assert express_batch_threshold(0) == 1
        assert express_batch_threshold(1) == 2
        assert express_batch_threshold(2) == 3
        assert express_batch_threshold(3) == EXPRESS_BATCH_STEADY
        assert express_batch_threshold(4) == EXPRESS_BATCH_STEADY
        assert express_batch_threshold(42) == EXPRESS_BATCH_STEADY

    def test_first_paint_threshold_is_one(self) -> None:
        """The first batch MUST fire at one buffered slide so the user
        sees a translation render within one LO-invocation of the first
        slide finishing translation, not within 6."""
        assert express_batch_threshold(0) == 1

    def test_fifty_slide_deck_batch_count_matches_schedule(self) -> None:
        """For a 50-slide deck, verify the batch schedule: 1+2+3 = 6
        slides across the first three batches, then (50-6)/6 = 7.33
        → 8 more batches (final is partial). Total: 11 batches."""
        remaining = 50
        batches = []
        batches_fired = 0
        while remaining > 0:
            threshold = express_batch_threshold(batches_fired)
            take = min(threshold, remaining)
            batches.append(take)
            remaining -= take
            batches_fired += 1
        assert batches[:3] == [1, 2, 3]
        assert all(b == 6 or b < 6 for b in batches[3:])
        assert sum(batches) == 50
        # Old flat-6 schedule: ceil(50/6) = 9 batches. New: 11.
        # Acceptable trade for progressive UX.
        assert len(batches) == 11


class TestPartialTranslatedWorkDirIsolation:
    """Concurrent express-batch renders must use disjoint work dirs.

    A shared `_express` dir would race: every call writes
    source.pptx, partial_translated.pptx, and express_minimal.pptx to
    the same paths. Under SCRIBE_SLIDE_RENDER_PARALLELISM=4 that would
    trample intermediate files and produce corrupted PDFs. The uuid
    suffix on the per-invocation scratch dir is the guard.
    """

    def test_work_dir_has_uuid_suffix(self, monkeypatch, tmp_path):

        from meeting_scribe.slides import worker as worker_mod

        seen_work_dirs: list[Path] = []

        def _spy_render(
            source_pptx: Path,
            translations: list[dict],
            slide_indices_0based: list[int],
            output_dir: Path,
            work_dir: Path,
        ) -> list[int]:
            seen_work_dirs.append(work_dir)
            return []

        monkeypatch.setattr(
            "meeting_scribe.slides.convert.render_partial_translated",
            _spy_render,
        )

        deck_dir = tmp_path / "deck"
        deck_dir.mkdir()
        translated = deck_dir / "translated"
        translated.mkdir()

        async def _run_two() -> None:
            await asyncio.gather(
                worker_mod.run_partial_translated_render(b"fake-pptx-bytes-1", [], [0], translated),
                worker_mod.run_partial_translated_render(b"fake-pptx-bytes-2", [], [1], translated),
            )

        asyncio.run(_run_two())

        assert len(seen_work_dirs) == 2
        # Both work dirs must be DISTINCT (otherwise race).
        assert seen_work_dirs[0] != seen_work_dirs[1], (
            "parallel run_partial_translated_render calls must use "
            "disjoint work dirs to avoid source.pptx / minimal.pptx "
            "file collisions"
        )
        # Both must carry the `_express_` prefix + uuid-hex suffix.
        for wd in seen_work_dirs:
            assert wd.name.startswith("_express_"), wd
            suffix = wd.name[len("_express_") :]
            assert len(suffix) == 32, f"expected uuid4 hex (32 chars), got {suffix!r}"


class TestAtomicWriteJsonRace:
    """meta.tmp was a fixed filename; concurrent writers raced on rename.

    The bug manifested as a silent translation skip when two threads
    raced on meta.json during the extract-text + render-originals
    parallel phase (2026-04-20). Guard: uuid-suffixed tmp filenames.
    """

    def test_concurrent_writes_to_same_path_succeed(self, tmp_path):
        import threading

        from meeting_scribe.util.atomic_io import atomic_write_json

        target = tmp_path / "meta.json"
        errors: list[Exception] = []

        def _writer(i: int) -> None:
            try:
                for _ in range(5):
                    atomic_write_json(target, {"worker": i})
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_writer, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"concurrent atomic_write_json raised: {errors}"
        # Target file must have the final shape - content from one of the
        # writers - not be missing or partial.
        import json as _json

        data = _json.loads(target.read_text())
        assert "worker" in data


class TestConvertPptxToImagesScratchDirIsolation:
    """`convert_pptx_to_images` used to share `/tmp/lo_render` across all
    callers, so a second concurrent deck's `shutil.rmtree(tmp_dir)` in
    the `finally` block would delete the first deck's in-flight PDF
    mid-render. mkdtemp gives every call its own scratch.
    """

    def test_each_call_uses_a_unique_scratch_dir(self, monkeypatch, tmp_path) -> None:
        from meeting_scribe.slides import convert as convert_mod

        seen_tmp_dirs: list[Path] = []

        def _spy_libreoffice(pptx_path: Path, out_dir: Path) -> Path:
            seen_tmp_dirs.append(out_dir)
            # Fabricate a PDF stub so the rest of the function has
            # something to copy. The real LO is not invoked.
            stub = out_dir / (pptx_path.stem + ".pdf")
            stub.write_bytes(b"%PDF-stub\n")
            return stub

        def _spy_page_count(_pdf: Path) -> int:
            return 1

        def _spy_render_page(_pdf: Path, _page: int, dest: Path) -> None:
            dest.write_bytes(b"\x89PNG\r\n")

        monkeypatch.setattr(convert_mod, "_libreoffice_pptx_to_pdf", _spy_libreoffice)
        monkeypatch.setattr(convert_mod, "_pdf_page_count", _spy_page_count)
        monkeypatch.setattr(convert_mod, "_pdftoppm_single_page", _spy_render_page)

        # Two pretend pptx files; the spies never actually read them.
        src_a = tmp_path / "a.pptx"
        src_a.write_bytes(b"pptx-a")
        src_b = tmp_path / "b.pptx"
        src_b.write_bytes(b"pptx-b")
        out_a = tmp_path / "out_a"
        out_b = tmp_path / "out_b"

        convert_mod.convert_pptx_to_images(src_a, out_a)
        convert_mod.convert_pptx_to_images(src_b, out_b)

        assert len(seen_tmp_dirs) == 2
        assert seen_tmp_dirs[0] != seen_tmp_dirs[1], (
            "convert_pptx_to_images must give every call a private "
            "scratch dir; shared dirs race on rmtree"
        )
        for d in seen_tmp_dirs:
            assert d.name.startswith("lo_render_"), d


class TestLibreofficePdfPathIsDeterministic:
    """`_libreoffice_pptx_to_pdf` used to glob `out_dir/*.pdf` and pick
    `sorted()[0]` - so a stale PDF from a prior crashed run, or another
    caller writing to the same dir, could substitute the wrong deck.
    The function now resolves the specific `<stem>.pdf` filename and
    refuses to silently substitute.
    """

    def test_picks_specific_dest_pdf_even_with_stale_siblings(self, monkeypatch, tmp_path) -> None:
        from meeting_scribe.slides import convert as convert_mod

        # Pretend no unoserver is reachable so we hit the subprocess path.
        monkeypatch.setattr(convert_mod, "_unoserver_endpoint", lambda: None)

        out_dir = tmp_path / "out"
        out_dir.mkdir()
        # A leftover from a prior crashed run - alphabetically first, so
        # sorted-glob would have returned this one.
        (out_dir / "aardvark.pdf").write_bytes(b"%PDF-stale\n")

        src = tmp_path / "presentation.pptx"
        src.write_bytes(b"pptx")

        def _fake_run(cmd, **_kw):
            # Simulate LibreOffice's --outdir behavior: it writes
            # <out_dir>/<stem>.pdf.
            dest = out_dir / "presentation.pdf"
            dest.write_bytes(b"%PDF-real\n")

            class _R:
                returncode = 0
                stderr = ""
                stdout = ""

            return _R()

        monkeypatch.setattr(convert_mod.subprocess, "run", _fake_run)

        result = convert_mod._libreoffice_pptx_to_pdf(src, out_dir)
        assert result == out_dir / "presentation.pdf", (
            "must return the deck's own PDF, not the stale sibling"
        )
        assert result.read_bytes() == b"%PDF-real\n"

    def test_raises_when_dest_pdf_missing(self, monkeypatch, tmp_path) -> None:
        from meeting_scribe.slides import convert as convert_mod

        monkeypatch.setattr(convert_mod, "_unoserver_endpoint", lambda: None)

        out_dir = tmp_path / "out"
        out_dir.mkdir()
        src = tmp_path / "deck.pptx"
        src.write_bytes(b"pptx")

        def _fake_run(cmd, **_kw):
            # Simulate the silent-failure mode: rc=0 but no PDF lands on
            # disk (libreoffice signal-killed mid-write, or wrote to a
            # different filter target).
            class _R:
                returncode = 0
                stderr = ""
                stdout = ""

            return _R()

        monkeypatch.setattr(convert_mod.subprocess, "run", _fake_run)

        with pytest.raises(RuntimeError, match="produced no PDF"):
            convert_mod._libreoffice_pptx_to_pdf(src, out_dir)


class TestLibreofficeLaunchSerialized:
    """Concurrent LibreOffice LAUNCHES fail even with per-invocation
    profiles: two headless instances started in the same instant race
    their startup and the loser exits 0 with an empty out_dir (the
    express first-slide render + originals render of one upload, 5/5
    uploads on the 2026-07-02 R2R box). `_LO_LAUNCH_LOCK` serializes
    every subprocess launch.
    """

    def test_subprocess_launches_never_overlap(self, monkeypatch, tmp_path) -> None:
        import threading
        import time as _time

        from meeting_scribe.slides import convert as convert_mod

        active = 0
        max_active = 0
        gauge = threading.Lock()

        def _fake_run(argv, **kwargs):
            nonlocal active, max_active
            with gauge:
                active += 1
                max_active = max(max_active, active)
            _time.sleep(0.05)
            # Emulate a successful conversion: write <stem>.pdf into --outdir.
            out_dir = Path(argv[argv.index("--outdir") + 1])
            src = Path(argv[-1])
            (out_dir / (src.stem + ".pdf")).write_bytes(b"%PDF-stub\n")
            with gauge:
                active -= 1

            class _R:
                returncode = 0
                stdout = ""
                stderr = ""

            return _R()

        monkeypatch.setattr(convert_mod.subprocess, "run", _fake_run)
        monkeypatch.setattr(convert_mod, "_unoserver_endpoint", lambda: None)

        srcs = []
        for name in ("a", "b", "c"):
            src = tmp_path / f"{name}.pptx"
            src.write_bytes(b"pptx")
            srcs.append(src)

        threads = [
            threading.Thread(
                target=convert_mod._libreoffice_pptx_to_pdf, args=(s, tmp_path / s.stem)
            )
            for s in srcs
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert max_active == 1, (
            f"LibreOffice launches overlapped (max concurrency {max_active}); "
            "_LO_LAUNCH_LOCK must serialize them"
        )
