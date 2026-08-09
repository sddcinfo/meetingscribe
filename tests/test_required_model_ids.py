"""The runtime model closure used by the pull step, the deploy gate, and the
versions surface. The key property: the gated diarization model AND its
gated_dependencies are in the closure only when diarization is the target state,
so a diarization box cannot pass a gate while a transitive dependency is missing,
and a no-diarization box never requires the gated weights.
"""

from __future__ import annotations

from meeting_scribe.recipes import required_model_ids

_CODER = "nvidia/Qwen3.6-35B-A3B-NVFP4"
_DIAR = "pyannote/speaker-diarization-community-1"
_DIAR_DEP = "pyannote/segmentation-3.0"


class TestRequiredModelIds:
    def test_no_diarization_excludes_gated_and_dep(self) -> None:
        ids = required_model_ids(include_shared=True, diarization_enabled=False)
        assert _CODER in ids  # shared coder included
        assert _DIAR not in ids
        assert _DIAR_DEP not in ids

    def test_diarization_includes_gated_and_its_dependency(self) -> None:
        ids = required_model_ids(include_shared=True, diarization_enabled=True)
        # The whole point: both the gated model and its transitive dependency.
        assert _DIAR in ids
        assert _DIAR_DEP in ids

    def test_include_shared_false_drops_coder(self) -> None:
        ids = required_model_ids(include_shared=False, diarization_enabled=False)
        assert _CODER not in ids
        # solo scribe models stay
        assert any("ASR" in m for m in ids)
