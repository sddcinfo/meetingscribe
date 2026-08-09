"""Tests for the recipe YAML loading system."""

from __future__ import annotations

import pytest

from meeting_scribe.recipes import all_model_ids, list_recipes, load_recipe


class TestRecipeLoader:
    """Recipe discovery and loading."""

    def test_list_recipes_returns_all(self):
        recipes = list_recipes()
        assert len(recipes) >= 3
        assert "qwen3.6-35b-translation" in recipes
        assert "sortformer-4spk" in recipes
        assert "qwen3-asr-vllm" in recipes

    def test_load_by_filename(self):
        recipe = load_recipe("qwen3.6-35b-translation")
        assert recipe["model_key"] == "translation"
        assert recipe["model_id"] == "nvidia/Qwen3.6-35B-A3B-NVFP4"
        assert recipe["port"] == 8010

    def test_load_by_model_key(self):
        recipe = load_recipe("translation")
        assert recipe["model_id"] == "nvidia/Qwen3.6-35B-A3B-NVFP4"

    def test_load_nonexistent_raises(self):
        with pytest.raises(FileNotFoundError, match="not found"):
            load_recipe("nonexistent-model")


class TestRecipeContent:
    """Recipe content validation."""

    def test_translation_recipe(self):
        r = load_recipe("translation")
        assert r["mode"] == "shared"
        assert r["tensor_parallel"] == 1
        assert r["port"] == 8010
        # Production-locked on the native NVFP4 checkpoint (vLLM 0.24.0)
        # since 2026-07-01; quantization stays empty so vLLM auto-detects
        # the checkpoint's modelopt_mixed config (forcing fp8 mismatches).
        assert r["model_id"] == "nvidia/Qwen3.6-35B-A3B-NVFP4"
        assert r["quantization"] == ""

    def test_diarization_recipe(self):
        r = load_recipe("diarization")
        assert r["port"] == 8001
        assert r["container_type"] == "pyannote"

    def test_asr_vllm_recipe(self):
        r = load_recipe("asr-vllm")
        assert r["port"] == 8003
        assert "ASR" in r["model_id"] or "asr" in r["model_id"].lower()


class TestAllModelIds:
    """Model ID collection for pull-models."""

    def test_all_model_ids_returns_list(self):
        ids = all_model_ids()
        assert isinstance(ids, list)
        assert len(ids) >= 3

    def test_all_model_ids_excludes_shared_by_default(self):
        """Default (include_shared=False) preserves the pre-2026-04-30
        behaviour for callers that don't opt in. Customer-install
        path must explicitly pass include_shared=True (see the
        bootstrap-time test below)."""
        ids = all_model_ids()
        assert "nvidia/Qwen3.6-35B-A3B-NVFP4" not in ids
        # ASR + TTS + diarization are scribe's responsibility and stay in.
        assert any("ASR" in mid for mid in ids)
        assert any("TTS" in mid for mid in ids)
        assert any("speaker-diarization" in mid for mid in ids)

    def test_all_model_ids_includes_shared_when_opted_in(self):
        """The customer-install bootstrap calls pull-models with
        --include-shared (the new CLI default) so a wipe-and-reinstall
        lands the autosre-owned Qwen3.6-35B-A3B-FP8 alongside the
        scribe-native models. Without it, autosre crash-loops on
        first boot with LocalEntryNotFoundError because the recipe's
        HF_HUB_OFFLINE=1 blocks any recovery download."""
        ids = all_model_ids(include_shared=True)
        assert "nvidia/Qwen3.6-35B-A3B-NVFP4" in ids
        # Scribe-native models must still be present.
        assert any("ASR" in mid for mid in ids)
        assert any("TTS" in mid for mid in ids)
        assert any("speaker-diarization" in mid for mid in ids)

    def test_all_model_ids_gated_only_returns_pyannote_pair(self):
        """`gated_only=True` returns ONLY the models that require a
        Hugging Face browser click-through. Today that's the two
        pyannote IDs (community-1 + the segmentation-3.0 sibling
        listed via gated_dependencies). The three Qwen models are
        Apache-2.0 open-weight and must NOT appear in this list."""
        ids = set(all_model_ids(include_shared=True, gated_only=True))
        assert ids == {
            "pyannote/speaker-diarization-community-1",
            "pyannote/segmentation-3.0",
        }

    def test_all_model_ids_gated_only_excludes_qwens(self):
        ids = all_model_ids(include_shared=True, gated_only=True)
        for mid in ids:
            assert not mid.startswith("Qwen/"), (
                f"Qwen models are Apache-2.0 open-weight and must not appear in "
                f"the gated-only list; got {mid}"
            )

    def test_all_model_ids_offline_set_excludes_gated_dependencies(self):
        """``include_gated_dependencies=False`` is the offline-runtime staging
        set: the gated recipe's own model_id (community-1), NOT the EULA-only
        ``segmentation-3.0`` sibling that the offline pod never loads. The
        enable preflight + the Settings "models present" check use this so they
        do not gate on a model that provision never stages."""
        offline = set(
            all_model_ids(include_shared=True, gated_only=True, include_gated_dependencies=False)
        )
        assert offline == {"pyannote/speaker-diarization-community-1"}
        assert "pyannote/segmentation-3.0" not in offline
        # The default (EULA) set still surfaces the dependency for acceptance.
        assert "pyannote/segmentation-3.0" in set(
            all_model_ids(include_shared=True, gated_only=True)
        )

    def test_no_port_collision(self):
        """Verify all recipes use distinct ports."""
        recipes = list_recipes()
        ports = {}
        for name in recipes:
            r = load_recipe(name)
            port = r.get("port")
            if port is not None:
                assert port not in ports, f"Port {port} collision: {name} vs {ports[port]}"
                ports[port] = name
