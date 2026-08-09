"""Tests that ``expected_speakers`` is honoured end-to-end through the
diarize merge path used by the live finalize phase B.

Phase B reads ``meta.expected_speakers`` and passes it to
``_diarize_full_audio``, which threads it into
``_merge_clusters_via_embeddings``. The merge code then forces extras
into their nearest neighbour by embedding similarity until the live
cluster count matches the hint. This test exercises that path directly
(the live finalize call is a thin wrapper around this code) using
synthetic embeddings so it doesn't need a real pyannote container.
"""

from __future__ import annotations

import numpy as np

from meeting_scribe.pipeline.diarize import _merge_clusters_via_embeddings


def _emb(seed: int, dim: int = 192) -> list[float]:
    rng = np.random.default_rng(seed)
    v = rng.normal(0, 1, dim).astype(np.float32)
    v /= np.linalg.norm(v)
    return v.tolist()


def _jitter(emb: list[float], seed: int = 42, strength: float = 0.05) -> list[float]:
    v = np.array(emb, dtype=np.float32)
    v += np.random.default_rng(seed).normal(0, strength, len(v)).astype(np.float32)
    v /= np.linalg.norm(v)
    return v.tolist()


def _seg(start_ms: int, end_ms: int, local_cluster_id: int, embedding: list[float]) -> dict:
    return {
        "start_ms": start_ms,
        "end_ms": end_ms,
        "local_cluster_id": local_cluster_id,
        "confidence": 0.9,
        "embedding": embedding,
    }


class TestExpectedSpeakersForcedAbsorb:
    """A meeting with 6 distinct local clusters but an
    ``expected_speakers=3`` hint must collapse to exactly 3 clusters."""

    def test_six_clusters_collapse_to_three(self) -> None:
        a = _emb(seed=10)
        b = _emb(seed=20)
        c = _emb(seed=30)

        # 6 segments, with three primary speakers (A/B/C) and three
        # secondary "ghost" clusters that are jittered variants of A/B/C
        # but assigned distinct local cluster ids so the merger sees them
        # as separate. Each primary has a large duration; each ghost has
        # a tiny duration so the forced-absorb step keeps the primaries.
        chunk1 = [
            _seg(0, 30_000, 0, a),  # A - 30 s
            _seg(30_000, 60_000, 1, b),  # B - 30 s
            _seg(60_000, 90_000, 2, c),  # C - 30 s
            _seg(90_000, 91_500, 3, _jitter(a, seed=11)),  # ghost-A - 1.5 s
            _seg(91_500, 93_000, 4, _jitter(b, seed=21)),  # ghost-B - 1.5 s
            _seg(93_000, 94_500, 5, _jitter(c, seed=31)),  # ghost-C - 1.5 s
        ]

        merged_std, _merged_excl = _merge_clusters_via_embeddings(
            [chunk1],
            expected_speakers=3,
        )
        speakers = {s["cluster_id"] for s in merged_std}
        assert len(speakers) == 3, (
            f"Expected 3 clusters after forced-absorb, got {len(speakers)}: {sorted(speakers)}"
        )

    def test_hint_of_two_collapses_further(self) -> None:
        """An overly-aggressive hint (2 when there are really 3) still
        produces exactly 2 clusters - operator hint is authoritative."""
        a = _emb(seed=10)
        b = _emb(seed=20)
        c = _emb(seed=30)

        chunk = [
            _seg(0, 20_000, 0, a),
            _seg(20_000, 40_000, 1, b),
            _seg(40_000, 60_000, 2, c),
        ]

        merged_std, _ = _merge_clusters_via_embeddings(
            [chunk],
            expected_speakers=2,
        )
        speakers = {s["cluster_id"] for s in merged_std}
        assert len(speakers) == 2

    def test_no_hint_keeps_natural_count(self) -> None:
        """Without a hint the natural merger output (governed by the
        merge threshold and ghost-absorb floor) is preserved. With three
        orthogonal speakers + jitter ghosts the natural count should be
        3 or 6 depending on how aggressively ghosts absorb. We assert
        it is NOT clamped to a smaller number - i.e. no silent forced-
        absorb when expected_speakers is None."""
        a = _emb(seed=10)
        b = _emb(seed=20)
        c = _emb(seed=30)

        chunk = [
            _seg(0, 30_000, 0, a),
            _seg(30_000, 60_000, 1, b),
            _seg(60_000, 90_000, 2, c),
        ]

        merged_std, _ = _merge_clusters_via_embeddings(
            [chunk],
            expected_speakers=None,
        )
        speakers = {s["cluster_id"] for s in merged_std}
        assert len(speakers) == 3
