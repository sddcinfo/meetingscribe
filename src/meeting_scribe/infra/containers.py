"""HuggingFace model pre-fetch for the GB10 model stack (k3s-only).

The backends run as k3s pods (`helm/meeting-scribe`); this module keeps the one
pre-flight helper that isn't k3s's job - pulling HuggingFace model weights into
the shared host cache (`/data/huggingface`) so the offline pods find them. The
container-lifecycle helpers were removed with docker-compose (k3s owns the pods).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from meeting_scribe import paths

if TYPE_CHECKING:
    from meeting_scribe.infra.local import LocalRunner
    from meeting_scribe.infra.ssh import SSHRunner

    # Either runner works - both expose `run`, `rsync`, etc.
    Runner = LocalRunner | SSHRunner
else:
    Runner = object

logger = logging.getLogger(__name__)


class ModelPullError(Exception):
    """A model download or offline-verification failed.

    Carries the model id, a failure ``kind`` ('gated' | 'http' | 'incomplete' |
    'other') and an operator-actionable ``hint``. Raised instead of letting a raw
    ``GatedRepoError`` propagate to the interpreter top level (which, under Python
    3.14 + the hf_hub threadpool, segfaulted on the customer box). The CLI layer
    renders ``hint``."""

    def __init__(self, model_id: str, kind: str, hint: str) -> None:
        self.model_id = model_id
        self.kind = kind
        self.hint = hint
        super().__init__(f"{model_id}: {hint}")


def verify_offline_resolves(model_id: str, hub_dir: str) -> tuple[bool, str]:
    """True when ``model_id`` is a COMPLETE snapshot resolvable with no network.

    Uses huggingface_hub's own offline path (``local_files_only=True``), the same
    resolution the ``HF_HUB_OFFLINE`` pods run, so a pass here means the pod will
    find every shard. Pure (no click): returns ``(ok, detail)``. ``hub_dir`` is the
    HF *hub* cache dir (``<cache>/hub``)."""
    from huggingface_hub import snapshot_download

    try:
        snapshot_download(repo_id=model_id, cache_dir=hub_dir, local_files_only=True)
    except Exception as exc:  # LocalEntryNotFoundError + any resolution failure
        return False, f"{type(exc).__name__}: {str(exc)[:200]}"
    return True, "complete"


def pull_models(
    ssh: Runner,
    model_ids: list[str],
    hf_cache_dir: str = str(paths.DEFAULT_HF_CACHE_DIR),
    *,
    hf_token: str | None = None,
) -> None:
    """Download models to the GB10's HuggingFace cache.

    For a LOCAL target the download runs in-process via
    ``huggingface_hub.snapshot_download`` - NOT the ``hf`` CLI. The shipped
    ``hf`` CLI is unreliable for scripting: a clean operator env has no venv bin
    on PATH (bare ``hf`` -> exit 127), and even by absolute path the typer/click
    build leaks ``ctx.exit()`` as an uncaught ``Exit`` so a *successful*
    download still returns exit 1. The Python API sidesteps both. (The legacy
    ``huggingface-cli`` is a no-op shim on huggingface_hub 1.x that silently
    empty-pulls, so it is never used.) A silent empty pull is the worst case
    here - the offline pods then crash-loop with ``LocalEntryNotFoundError`` on
    first start - so failures are raised, never swallowed.

    For a REMOTE SSH target the in-process API would download to THIS box, not
    the remote, so the ``hf`` CLI is run on the remote over SSH instead.

    Args:
        ssh: Runner (Local or SSH) targeting the GB10 node.
        model_ids: List of HuggingFace model IDs to download.
        hf_cache_dir: Path to the HF cache root on the GB10. Weights land
            under ``{hf_cache_dir}/hub/<repo>``.
        hf_token: Optional HuggingFace token for gated repos. For the local
            path it is passed directly to ``snapshot_download``; otherwise the
            ambient ``HF_TOKEN`` env (set by the bootstrap) is used.
    """
    if getattr(ssh, "ssh_target", None) == "local":
        _pull_models_local(model_ids, hf_cache_dir, hf_token)
        return

    # Remote target: run the hf CLI on the box over SSH (its own PATH/venv).
    prev_token = os.environ.get("HF_TOKEN")
    if hf_token:
        os.environ["HF_TOKEN"] = hf_token
    try:
        for model_id in model_ids:
            logger.info("Downloading model: %s", model_id)
            ssh.run(
                [
                    "bash",
                    "-c",
                    f'HF_HOME="{hf_cache_dir}" hf download "{model_id}"',
                ],
                timeout=3600,
                check=True,
            )
        # Verify on the TARGET, not here: a local snapshot_download would check
        # the caller's cache, not the GB10's. The remote subcommand resolves each
        # model offline in the box's own cache and exits nonzero if incomplete.
        ssh.run(
            ["meeting-scribe", "gb10", "verify-models", "--json", *model_ids],
            timeout=300,
            check=True,
        )
    finally:
        if hf_token:
            if prev_token is None:
                os.environ.pop("HF_TOKEN", None)
            else:
                os.environ["HF_TOKEN"] = prev_token


def _pull_models_local(model_ids: list[str], hf_cache_dir: str, hf_token: str | None) -> None:
    """Download each model in-process via the huggingface_hub API.

    ``snapshot_download`` writes into ``{hf_cache_dir}/hub`` (the
    ``HF_HUB_CACHE`` layout the offline pods read). Any failure (network,
    auth, gated EULA) raises, so a partial/empty pull is never mistaken for
    success.
    """
    from huggingface_hub import snapshot_download
    from huggingface_hub.errors import GatedRepoError, HfHubHTTPError

    cache_dir = str(Path(hf_cache_dir) / "hub")
    token = hf_token or os.environ.get("HF_TOKEN") or None
    for model_id in model_ids:
        logger.info("Downloading model: %s", model_id)
        # Catch per-model at the snapshot_download call site so a gated 403 is
        # turned into a clean ModelPullError here, never propagated raw to the
        # top level (that path segfaulted under Python 3.14 + the hf_hub
        # threadpool on the customer box).
        try:
            snapshot_download(repo_id=model_id, cache_dir=cache_dir, token=token)
        except GatedRepoError as exc:
            raise ModelPullError(
                model_id,
                "gated",
                f"access to this gated repo is restricted. Accept the EULA at "
                f"https://huggingface.co/{model_id} with this HF token, then re-run. "
                f"If this box does not run diarization, pull with "
                f"--no-include-diarization instead.",
            ) from exc
        except HfHubHTTPError as exc:
            raise ModelPullError(
                model_id, "http", f"HTTP error from the Hub: {str(exc)[:200]}"
            ) from exc
        except Exception as exc:
            raise ModelPullError(
                model_id, "other", f"{type(exc).__name__}: {str(exc)[:200]}"
            ) from exc
    # Post-pull: confirm each model resolves OFFLINE. A partial pull that did not
    # raise is still useless to the HF_HUB_OFFLINE pods, so catch it at the source
    # (provision step 4b) rather than at deploy.
    for model_id in model_ids:
        ok, detail = verify_offline_resolves(model_id, cache_dir)
        if not ok:
            raise ModelPullError(
                model_id, "incomplete", f"pulled but does not resolve offline ({detail}); re-run."
            )
