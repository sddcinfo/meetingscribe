"""Smoke test for benchmarks/replay_translate.py.

Confirms the whole pipe: read a real journal.jsonl shape via
load_journal_segments, re-translate through a mocked endpoint using the
production payload, write a candidate journal.jsonl, and read that
candidate back with the very same loader judge_translation.py uses -
the contract the tool exists to satisfy.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

BENCH_DIR = Path(__file__).resolve().parents[1] / "benchmarks"
EVAL_DIR = Path(__file__).resolve().parents[1] / "scripts" / "eval"
sys.path.insert(0, str(BENCH_DIR))
sys.path.insert(0, str(EVAL_DIR))

import replay_translate
from judge_segments import load_journal_segments


def _write_source_journal(path: Path) -> None:
    events = [
        {
            "segment_id": "s1",
            "revision": 0,
            "is_final": True,
            "start_ms": 0,
            "end_ms": 1000,
            "language": "ja",
            "text": "こんにちは",
            "translation": {"status": "done", "text": "Hello (old)", "target_language": "en"},
        },
        {
            "segment_id": "s2",
            "revision": 0,
            "is_final": True,
            "start_ms": 1000,
            "end_ms": 2000,
            "language": "ja",
            "text": "ありがとう",
            "translation": {"status": "done", "text": "Thank you (old)", "target_language": "en"},
        },
    ]
    path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events))


# Captured before any test monkeypatches httpx.Client on the shared module -
# the factory below must build real clients, not recurse into itself.
_RealClient = httpx.Client


def _mock_client_factory(seen_payloads: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "candidate-model"}]})
        body = json.loads(request.content)
        seen_payloads.append(body)
        reply = f"REPLAYED[{body['messages'][1]['content']}]"
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}], "usage": {}})

    def make_client(*args, **kwargs):
        return _RealClient(transport=httpx.MockTransport(handler), timeout=60.0)

    return make_client


def test_replay_writes_a_journal_the_judge_loader_can_read_back(tmp_path, monkeypatch):
    journal_in = tmp_path / "journal.jsonl"
    journal_out = tmp_path / "candidate" / "journal.jsonl"
    _write_source_journal(journal_in)

    seen_payloads: list[dict] = []
    monkeypatch.setattr(replay_translate.httpx, "Client", _mock_client_factory(seen_payloads))

    replay_translate.replay(journal_in, journal_out, "http://fake", "auto", 1234, None)

    segs = load_journal_segments(journal_out)
    assert len(segs) == 2
    assert segs[0].segment_id == "s1"
    assert segs[0].candidate_translation == "REPLAYED[こんにちは]"
    assert segs[1].candidate_translation == "REPLAYED[ありがとう]"

    # Production payload shape, not the benchmark's legacy 0.1/200 shape.
    assert seen_payloads[0]["temperature"] == 0.3
    assert seen_payloads[0]["max_tokens"] == 256
    assert seen_payloads[0]["chat_template_kwargs"] == {"enable_thinking": False}
    assert seen_payloads[0]["stream"] is False
    assert seen_payloads[0]["model"] == "candidate-model"

    # Seeds increment per segment from the base seed.
    assert seen_payloads[0]["seed"] == 1234
    assert seen_payloads[1]["seed"] == 1235

    sidecar = Path(str(journal_out) + ".stats.json")
    stats = json.loads(sidecar.read_text())
    assert stats["count"] == 2
    assert {"count", "mean", "p50", "p95", "max"} <= stats.keys()


def test_replay_respects_limit(tmp_path, monkeypatch):
    journal_in = tmp_path / "journal.jsonl"
    journal_out = tmp_path / "candidate.jsonl"
    _write_source_journal(journal_in)

    seen_payloads: list[dict] = []
    monkeypatch.setattr(replay_translate.httpx, "Client", _mock_client_factory(seen_payloads))

    replay_translate.replay(journal_in, journal_out, "http://fake", "auto", 1234, 1)

    segs = load_journal_segments(journal_out)
    assert len(segs) == 1
    assert segs[0].segment_id == "s1"


def test_replay_raises_on_empty_journal(tmp_path, monkeypatch):
    journal_in = tmp_path / "empty.jsonl"
    journal_in.write_text("")
    journal_out = tmp_path / "out.jsonl"

    with pytest.raises(SystemExit):
        replay_translate.replay(journal_in, journal_out, "http://fake", "auto", 1234, None)
