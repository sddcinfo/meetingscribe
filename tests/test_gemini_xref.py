"""Hermetic tests for the gemini-xref cross-validation harness.

No network: Gemini is faked and the local MT backend is patched. These guard the
correctness + safety properties the plan review (codex) called out:

- MT/e2e events use the ``translation.text`` shape the scorer actually reads
  (a flat-``text`` regression would score empty hypotheses) -- P1-4.
- Outputs refuse to land under the repo worktree -- P1-3.
- gemini-xref's local MT disables the shared autosre translation log -- P1-2.
- Consent is required before any upload -- P1-1.
- GPU admission refusals skip a window instead of force-taking the lease -- P0-1.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from benchmarks.eval_suite import artifact_io as io
from benchmarks.eval_suite import gemini_xref as gx
from benchmarks.eval_suite import live_replay, metrics_ref


class FakeGemini:
    """Stand-in for GeminiClient with canned, deterministic replies."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    async def __aenter__(self) -> FakeGemini:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def transcribe(self, wav_b64: str, *, lang_hint: str | None = None) -> str:
        self.calls.append(("transcribe", len(wav_b64)))
        return "hello world"

    async def translate_text(self, text: str, *, source: str = "en", target: str = "ja") -> str:
        self.calls.append(("translate", text))
        return "こんにちは世界"

    async def speech_to_translation(
        self, wav_b64: str, *, source: str = "en", target: str = "ja"
    ) -> str:
        self.calls.append(("e2e", len(wav_b64)))
        return "やあ世界"


def _fast_pacer() -> gx._Pacer:
    return gx._Pacer(rpm=10**9)  # effectively no sleep


# --- event shapes the scorers read (P1-4) -----------------------------------


def test_asr_event_is_flat_text_and_aligns() -> None:
    w = {"start_ms": 0, "end_ms": 100, "reference_text": "hello world", "asr_text": "hi"}
    ev = gx._asr_event(w, "hello world")
    assert ev["text"] == "hello world"
    aligned = metrics_ref.align_to_windows([ev], [w], field="text")
    assert aligned[0]["hypothesis"] == "hello world"


def test_mt_event_uses_translation_text_shape() -> None:
    w = {"start_ms": 0, "end_ms": 100, "source_en": "hi", "reference_ja": "やあ"}
    ev = gx._mt_event(w, "こんにちは")
    # The MT scorer reads ev['translation']['text'], not a flat 'text' field.
    assert ev["translation"]["text"] == "こんにちは"
    aligned = metrics_ref.align_to_windows([ev], [w], field="translation_text")
    assert aligned[0]["hypothesis"] == "こんにちは"  # non-empty: guards P1-4
    scored = metrics_ref.score_mt_against_interpreter([ev], [w])
    assert scored["n_windows"] == 1


# --- stage drivers ----------------------------------------------------------


def test_run_asr_builds_local_and_gemini_columns() -> None:
    fake = FakeGemini()
    w = {"start_ms": 0, "end_ms": 100, "reference_text": "hello world", "asr_text": "hello word"}
    out = asyncio.run(gx._run_asr(fake, bytes(8000), [w], _fast_pacer()))
    assert out["n_windows"] == 1
    row = out["windows"][0]
    assert row["gemini_text"] == "hello world"
    assert row["local_text"] == "hello word"
    assert [c[0] for c in fake.calls] == ["transcribe"]


def test_run_mt_with_local(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGemini()
    w = {"start_ms": 0, "end_ms": 100, "source_en": "hi", "reference_ja": "やあ"}

    async def fake_local(windows: list[dict], translate_url: str = "") -> dict[int, str]:
        return {0: "ローカル訳"}

    monkeypatch.setattr(gx, "_local_translate", fake_local)
    out = asyncio.run(gx._run_mt(fake, [w], _fast_pacer(), with_comet=False, local_mt=True))
    row = out["windows"][0]
    assert row["gemini_ja"] == "こんにちは世界"
    assert row["local_ja"] == "ローカル訳"
    assert "skipped" not in out["local"]


def test_run_mt_skips_local_when_disabled() -> None:
    fake = FakeGemini()
    w = {"start_ms": 0, "end_ms": 100, "source_en": "hi", "reference_ja": "やあ"}
    out = asyncio.run(gx._run_mt(fake, [w], _fast_pacer(), with_comet=False, local_mt=False))
    assert out["local"] == {"skipped": "local MT unavailable"}
    assert "local_ja" not in out["windows"][0]


def test_run_e2e_builds_translation_events() -> None:
    fake = FakeGemini()
    w = {"start_ms": 0, "end_ms": 100, "reference_ja": "やあ"}
    out = asyncio.run(gx._run_e2e(fake, bytes(8000), [w], _fast_pacer()))
    assert out["windows"][0]["gemini_ja"] == "やあ世界"
    assert [c[0] for c in fake.calls] == ["e2e"]


# --- local MT side effects (P0-1, P1-2) -------------------------------------


def test_local_translate_skips_on_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    from meeting_scribe.runtime.gpu_admission import AdmissionRefused

    class RefusingBackend:
        def __init__(self, *a: object, **k: object) -> None:
            pass

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        async def translate(self, text: str, src: str, tgt: str) -> str:
            raise AdmissionRefused("prod is recording")

    monkeypatch.setattr(
        "meeting_scribe.backends.translate_vllm.VllmTranslateBackend", RefusingBackend
    )
    out = asyncio.run(gx._local_translate([{"start_ms": 0, "source_en": "hi"}]))
    assert out == {}  # skipped, not raised, not force-taken


def test_local_translate_disables_autosre_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class CapturingBackend:
        def __init__(self, *a: object, **k: object) -> None:
            captured.update(k)

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        async def translate(self, text: str, src: str, tgt: str) -> str:
            return "訳"

    monkeypatch.setattr(
        "meeting_scribe.backends.translate_vllm.VllmTranslateBackend", CapturingBackend
    )
    out = asyncio.run(gx._local_translate([{"start_ms": 0, "source_en": "hi"}]))
    assert captured.get("log_translations") is False  # P1-2: no shared sink
    assert out == {0: "訳"}


# --- off-repo write guard (P1-3) --------------------------------------------


def test_assert_off_repo_refuses_under_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    under = io.repo_root() / "tmp_eval_results"
    monkeypatch.setenv("SDDC_EVAL_RESULTS", str(under))
    with pytest.raises(gx.PreflightError):
        gx.assert_off_repo()


def test_write_outputs_offrepo_report_is_aggregate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SDDC_EVAL_RESULTS", str(tmp_path))
    comparison = {
        "meeting": "m",
        "model": "gemini-3.5-flash",
        "generated_at": "T",
        "gemini_calls": 1,
        "results": {
            "asr": {
                "n_windows": 1,
                "local": {"wer": 0.10, "cer": 0.05},
                "gemini": {"wer": 0.20, "cer": 0.10},
                "windows": [
                    {
                        "start_ms": 0,
                        "end_ms": 100,
                        "reference_text": "secret gold text",
                        "local_text": "secret local text",
                        "gemini_text": "secret gemini text",
                    }
                ],
            }
        },
    }
    out_dir = gx.write_outputs(comparison, "T")
    assert (out_dir / "comparison.json").exists()
    report = (out_dir / "report.md").read_text()
    assert "WER" in report
    # aggregate-only: no verbatim window text leaks into the human report
    assert "secret" not in report


# --- CLI surface (P1-1, dry-run, preflight) ---------------------------------


def _seed_refs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mid: str) -> Path:
    refs = tmp_path / "refs"
    refs.mkdir()
    (refs / f"wer_{mid}.jsonl").write_text(
        json.dumps({"start_ms": 0, "end_ms": 100, "reference_text": "a", "asr_text": "b"}) + "\n"
    )
    (refs / f"interp_{mid}.jsonl").write_text(
        json.dumps({"start_ms": 0, "end_ms": 100, "source_en": "hi", "reference_ja": "やあ"}) + "\n"
    )
    monkeypatch.setenv("SDDC_EVAL_REFS", str(refs))
    corpus = tmp_path / "corpus"
    (corpus / mid / "audio").mkdir(parents=True)
    (corpus / mid / "audio" / "recording.pcm").write_bytes(bytes(8000))
    return corpus


def test_consent_required_before_upload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setenv("SDDC_EVAL_RESULTS", str(tmp_path / "out"))
    monkeypatch.delenv("GEMINI_XREF_ALLOW_UPLOAD", raising=False)
    rc = gx.main(["--mode", "asr"])
    assert rc == 2
    assert "allow-gemini-upload" in capsys.readouterr().err


def test_dry_run_reports_plan_without_consent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    mid = "testmtg"
    corpus = _seed_refs(tmp_path, monkeypatch, mid)
    monkeypatch.setenv("SDDC_EVAL_RESULTS", str(tmp_path / "out"))
    rc = gx.main(["--mode", "all", "--dry-run", "--meeting-id", mid, "--corpus-dir", str(corpus)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "planned Gemini calls: 3" in out  # 1 wer + 1 interp(mt) + 1 interp(e2e)


# --- low-level helpers ------------------------------------------------------


def test_slice_pcm_offsets() -> None:
    pcm = bytes(8000)
    clip, start = live_replay._slice_pcm(pcm, (0, 100), None)
    assert start == 0 and len(clip) == 3200  # 100ms @ 16kHz s16le = 1600 samples
    clip2, start2 = live_replay._slice_pcm(pcm, (100, 200), None)
    assert start2 == 1600 and len(clip2) == 3200


def test_gemini_client_requires_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from benchmarks.eval_suite.gemini_client import GeminiClient, GeminiError

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(GeminiError):
        GeminiClient()
