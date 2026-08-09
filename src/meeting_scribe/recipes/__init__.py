"""Embedded model recipes for meeting-scribe on GB10.

Recipes are YAML files defining model configs, vLLM parameters,
and container settings. Pattern adapted from auto-sre.
"""

from __future__ import annotations

from pathlib import Path

import yaml  # type: ignore[import-untyped]

RECIPES_DIR = Path(__file__).parent


def list_recipes() -> list[str]:
    """List available recipe short names."""
    return sorted(p.stem for p in RECIPES_DIR.glob("*.yaml"))


def load_recipe(name: str) -> dict:
    """Load a recipe by short name or model key.

    Args:
        name: Recipe filename stem (e.g., "qwen3.6-35b-translation")
              or model_key value (e.g., "translation").

    Returns:
        Recipe dict with all fields.

    Raises:
        FileNotFoundError: If recipe doesn't exist.
    """
    path = RECIPES_DIR / f"{name}.yaml"
    if path.exists():
        return _load_yaml(path)

    for recipe_path in RECIPES_DIR.glob("*.yaml"):
        recipe = _load_yaml(recipe_path)
        if recipe.get("model_key") == name:
            return recipe

    available = ", ".join(list_recipes())
    msg = f"Recipe '{name}' not found. Available: {available}"
    raise FileNotFoundError(msg)


def all_model_ids(
    include_shared: bool = False,
    gated_only: bool = False,
    include_gated: bool = True,
    include_gated_dependencies: bool = True,
) -> list[str]:
    """HuggingFace model IDs that meeting-scribe needs cached locally.

    Args:
        include_shared: When False (default - preserves the
            pre-2026-04-30 behaviour for any caller that depended
            on it), skip recipes flagged ``mode: shared`` (the
            autosre-owned translation model). When True, include
            them - required by the customer-install bootstrap
            because customer GB10s always run autosre alongside
            meeting-scribe and a wipe-and-reinstall MUST land a
            fully-cached /data/huggingface so neither stack races
            a download on first start.
        gated_only: When True, include only models that require a
            one-time Hugging Face browser click-through (``gated: true``
            in the recipe). Each gated recipe also contributes any
            ``gated_dependencies`` entries - sibling model IDs that
            ship under the same gating policy on a separate model
            card (e.g. ``pyannote/segmentation-3.0`` is a dependency
            of community-1 and needs its own per-model acceptance).
            Used by ``meeting-scribe setup`` to prompt the operator
            for just the URLs that actually need a browser click and
            by ``hf_preflight.validate_hf_access`` to verify the
            token has accepted those EULAs.
        include_gated_dependencies: When True (default), gated recipes
            also contribute their ``gated_dependencies`` (the EULA
            siblings above). Set False to get only the gated recipes'
            own ``model_id`` - the set that must actually be staged in
            the offline HF cache for the ``HF_HUB_OFFLINE`` pod to run.
            The dependencies are an initial-download EULA-acceptance
            concern, NOT an offline-runtime staging requirement
            (community-1 is self-contained and never loads the
            standalone ``segmentation-3.0`` repo at runtime), so the
            enable preflight + the Settings "models present" check pass
            False to avoid gating on a model that is never staged.
        include_gated: When False, skip recipes flagged ``gated:
            true`` (the diarization model). Used by the provision
            pre-pull on a no-diarization box, where the operator
            never accepted the pyannote EULA so the gated model must
            not be in the pull set.

    The original docstring noted the shared-skip was to "not waste
    ~17 GB on a model that runs out of process anyway". That
    rationale held when customer devices weren't running their own
    autosre instance. After the customer-install path was unified
    in bootstrap.sh:292+, customer devices DO run autosre locally,
    and the 35B becomes mandatory cargo on the device - wiping +
    reinstalling without it leaves autosre crash-looping on first
    boot with `LocalEntryNotFoundError` because `HF_HUB_OFFLINE=1`
    blocks the recovery download.
    """
    ids: list[str] = []
    for recipe_path in sorted(RECIPES_DIR.glob("*.yaml")):
        recipe = _load_yaml(recipe_path)
        if not include_shared and recipe.get("mode") == "shared":
            continue
        if gated_only and not recipe.get("gated"):
            continue
        if not include_gated and recipe.get("gated"):
            # The diarization (pyannote) model is gated and only needed when
            # diarization is enabled. A no-diarization box must not try to pull
            # it: the operator never accepted its EULA, so validate_hf_access
            # would fail the whole pull.
            continue
        model_id = recipe.get("model_id")
        if model_id:
            ids.append(model_id)
        if gated_only and include_gated_dependencies:
            for dep in recipe.get("gated_dependencies") or []:
                if dep and dep not in ids:
                    ids.append(dep)
    return ids


def required_model_ids(*, include_shared: bool, diarization_enabled: bool) -> list[str]:
    """The full runtime model closure that must be cached offline before a deploy.

    Unlike ``all_model_ids`` (whose ``gated_dependencies`` only surface under
    ``gated_only``), this returns the complete set the ``HF_HUB_OFFLINE`` pods
    resolve at runtime: every solo model, the shared coder when ``include_shared``,
    and the gated diarization model PLUS its ``gated_dependencies`` only when
    diarization is the target state. A diarization box that caches the main
    pyannote weight but not its segmentation dependency would otherwise pass a
    naive gate and then CrashLoop, so the dependency is part of the closure here.

    ``diarization_enabled`` MUST be the operation's TARGET state (see
    ``runtime.diarization_target.target_diarization_enabled``), never the
    currently-deployed Helm release.
    """
    ids: list[str] = []
    for recipe_path in sorted(RECIPES_DIR.glob("*.yaml")):
        recipe = _load_yaml(recipe_path)
        if not include_shared and recipe.get("mode") == "shared":
            continue
        if recipe.get("gated") and not diarization_enabled:
            # Gated diarization model only belongs in the closure when diarization
            # is the target: a no-diarization box never accepted its EULA.
            continue
        model_id = recipe.get("model_id")
        if model_id and model_id not in ids:
            ids.append(model_id)
        if recipe.get("gated") and diarization_enabled:
            for dep in recipe.get("gated_dependencies") or []:
                if dep and dep not in ids:
                    ids.append(dep)
    return ids


def _load_yaml(path: Path) -> dict:
    """Load a YAML file and return its contents as a dict."""
    text = path.read_text()
    if not text.strip():
        return {}
    result = yaml.safe_load(text)
    if not isinstance(result, dict):
        return {}
    return result
