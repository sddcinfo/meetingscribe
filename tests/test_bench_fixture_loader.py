"""Loader contract for benchmarks/_fixture.py.

tts_studio samples are synthesis targets: a sha256-pinned {voice, text}
json with NO reference wav. Every other kind keeps the wav requirement.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from benchmarks._fixture import load_samples


def _write_manifest(tmp_path: Path, samples: list[dict]) -> None:
    lines = ["samples:"]
    for s in samples:
        lines.append(f"- id: {s['id']}")
        for key in ("kind", "language", "sha256", "description"):
            if key in s:
                lines.append(f"  {key}: {s[key]}")
    manifest = tmp_path / "MANIFEST.yaml"
    manifest.write_text("\n".join(lines) + "\n")


def _patch_manifest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import benchmarks._fixture as fixture_mod

    monkeypatch.setattr(fixture_mod, "MANIFEST_PATH", tmp_path / "MANIFEST.yaml")


def test_tts_studio_resolves_json_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "tts_studio" / "tts_en_demo.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"voice": "aiden", "text": "hello"}) + "\n")
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    _write_manifest(
        tmp_path,
        [
            {
                "id": "tts_en_demo",
                "kind": "tts_studio",
                "language": "en",
                "sha256": digest,
                "description": "demo",
            }
        ],
    )
    _patch_manifest(monkeypatch, tmp_path)

    samples = load_samples(tmp_path, kind="tts_studio")
    assert len(samples) == 1
    assert samples[0].path == target
    assert samples[0].path.suffix == ".json"


def test_tts_studio_checksum_still_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "tts_studio" / "tts_en_demo.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"voice": "aiden", "text": "hello"}) + "\n")
    _write_manifest(
        tmp_path,
        [
            {
                "id": "tts_en_demo",
                "kind": "tts_studio",
                "language": "en",
                "sha256": "0" * 64,
                "description": "demo",
            }
        ],
    )
    _patch_manifest(monkeypatch, tmp_path)

    with pytest.raises(ValueError, match="Checksum drift"):
        load_samples(tmp_path, kind="tts_studio")


def test_other_kinds_still_require_wav(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_manifest(
        tmp_path,
        [
            {
                "id": "fleurs_en_000",
                "kind": "asr",
                "language": "en",
                "sha256": "0" * 64,
                "description": "demo",
            }
        ],
    )
    _patch_manifest(monkeypatch, tmp_path)

    with pytest.raises(FileNotFoundError, match=r"fleurs_en_000.*\.wav"):
        load_samples(tmp_path, kind="asr")


def test_pinned_tts_studio_fixtures_load_from_data_dir() -> None:
    """The committed manifest's tts_studio set must resolve on this box."""
    fixture_dir = Path("/data/meeting-scribe-fixtures")
    if not fixture_dir.exists():
        pytest.skip("fixture store not present on this machine")
    samples = load_samples(fixture_dir, kind="tts_studio")
    assert len(samples) >= 20
    languages = {s.language for s in samples}
    assert {"en", "ja"} <= languages
    for s in samples:
        meta = json.loads(s.path.read_text())
        assert meta["voice"] and meta["text"]
