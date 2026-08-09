"""Effective TARGET diarization resolution + durable intent.

The contract that matters: the precedence is explicit flag > values > persisted
intent > chart default, an OMITTED flag (None) must NOT override persisted intent,
and the intent persists durably so a status/remediation run after a failed deploy
still sees the box's intended config.
"""

from __future__ import annotations

import pytest

from meeting_scribe.runtime import diarization_target as dt


@pytest.fixture
def isolated_root(tmp_path, monkeypatch):
    monkeypatch.setattr(dt.paths, "data_root", lambda: tmp_path)
    return tmp_path


class TestPersistAndRead:
    def test_round_trip_true(self, isolated_root) -> None:
        dt.persist_intent(True)
        assert dt.read_persisted_intent() is True

    def test_round_trip_false(self, isolated_root) -> None:
        dt.persist_intent(False)
        assert dt.read_persisted_intent() is False

    def test_absent_is_none(self, isolated_root) -> None:
        assert dt.read_persisted_intent() is None


class TestPrecedence:
    def test_explicit_flag_wins_over_everything(self, isolated_root) -> None:
        dt.persist_intent(False)
        assert dt.target_diarization_enabled(explicit_flag=True, values_inputs=False) is True

    def test_values_win_when_flag_omitted(self, isolated_root) -> None:
        dt.persist_intent(False)
        assert dt.target_diarization_enabled(explicit_flag=None, values_inputs=True) is True

    def test_omitted_flag_does_not_override_persisted_intent(self, isolated_root) -> None:
        # The core bug class: an omitted flag must fall through to persisted intent,
        # not silently behave like a defaulted False.
        dt.persist_intent(True)
        assert dt.target_diarization_enabled(explicit_flag=None) is True

    def test_chart_default_when_nothing_set(self, isolated_root) -> None:
        assert dt.target_diarization_enabled() is dt._CHART_DEFAULT_DIARIZATION
        assert dt._CHART_DEFAULT_DIARIZATION is False
