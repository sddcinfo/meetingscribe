"""Regression guards around the shared translation recipe + the k3s-only invariant.

History: the 2026-04-14 OOM came from ``gb10_up`` launching a duplicate 35B
translation container. The fix removed the docker launch path; the box is now
**k3s-only** and docker-compose has been eradicated entirely. These tests keep
both facts from rotting: the translation recipe stays ``mode: shared`` (autosre
owns the 35B), and the compose machinery does not creep back.
"""

from __future__ import annotations

import importlib
from pathlib import Path

REPO = Path(__file__).parent.parent


def test_translation_recipe_still_marked_shared():
    """If someone drops `mode: shared` from the translation recipe, every
    downstream check based on that sentinel stops working. Catch it here."""
    from meeting_scribe.recipes import load_recipe

    recipe = load_recipe("qwen3.6-35b-translation")
    assert recipe.get("mode") == "shared", (
        "qwen3.6-35b-translation.yaml must set `mode: shared` - it's the "
        "documentation sentinel that says 'managed by autosre, not by scribe'"
    )


def test_start_container_is_removed():
    """The per-container docker lifecycle helpers stay gone (k3s owns pods)."""
    from meeting_scribe.infra import containers

    for gone in ("start_container", "stop_container", "restart_container", "list_containers"):
        assert not hasattr(containers, gone), (
            f"{gone} was removed with the docker→k3s migration; k3s owns pod lifecycle"
        )


def test_docker_compose_is_eradicated():
    """The k3s-only invariant: no docker-compose file and no compose module."""
    assert not (REPO / "docker-compose.gb10.yml").exists(), (
        "docker-compose.gb10.yml is back - the appliance is k3s-only; the stack "
        "lives in helm/meeting-scribe, not docker compose"
    )
    src = REPO / "src" / "meeting_scribe"
    assert not (src / "infra" / "compose.py").exists(), "infra/compose.py is back (k3s-only)"
    # The module must not be importable either.
    try:
        importlib.import_module("meeting_scribe.infra.compose")
    except ImportError:
        pass
    else:  # pragma: no cover - only hit on regression
        raise AssertionError("meeting_scribe.infra.compose is importable again (k3s-only)")
