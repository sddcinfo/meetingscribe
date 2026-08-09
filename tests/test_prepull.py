"""Tests for the online image pre-pull + wedged-release recovery hardening.

Covers the cold-box deploy fix: images are pre-pulled into containerd OUTSIDE the
bounded ``helm --wait``, a wedged helm release self-heals before a re-deploy, and
``--stack all`` pulls under one shared budget. All subprocess / cluster
interactions are mocked - no live k3s required.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from meeting_scribe.cli import cli
from meeting_scribe.cli.k3s import DeployInputs, resolve_deploy_inputs
from meeting_scribe.k3s import _core, _predeploy

_TEMPLATE_YAML = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: vllm
spec:
  template:
    spec:
      initContainers:
        - name: init
          image: busybox:1.36
      containers:
        - name: vllm
          image: vllm/vllm-openai@sha256:abc
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: preempt-patch
data:
  patch.py: |
    # image: this/should/NOT/be/pulled:latest
    print("hello")
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: localonly
spec:
  template:
    spec:
      containers:
        - name: localonly
          image: local/only:1.0
          imagePullPolicy: Never
"""


def _completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> MagicMock:
    proc = MagicMock()
    proc.returncode = returncode
    proc.stdout = stdout
    proc.stderr = stderr
    return proc


# ---------------------------------------------------------------------------
# chart_image_refs: structural parse, ignores ConfigMap text, skips Never
# ---------------------------------------------------------------------------


class TestChartImageRefs:
    def test_structural_parse_ignores_configmap_and_never(self, tmp_path) -> None:
        with patch(
            "meeting_scribe.k3s._predeploy.subprocess.run",
            return_value=_completed(stdout=_TEMPLATE_YAML),
        ):
            refs = _predeploy.chart_image_refs(
                tmp_path, release="r", namespace="n", render_args=["--set", "x=1"]
            )
        # initContainer first, then container; the ConfigMap `image:` text line and
        # the imagePullPolicy: Never container are both excluded.
        assert refs == ["busybox:1.36", "vllm/vllm-openai@sha256:abc"]
        assert "local/only:1.0" not in refs
        assert not any("NOT/be/pulled" in r for r in refs)

    def test_helm_template_failure_raises_without_leaking_stdout(self, tmp_path) -> None:
        # stdout could carry a rendered Secret; only stderr is surfaced on failure.
        with (
            patch(
                "meeting_scribe.k3s._predeploy.subprocess.run",
                return_value=_completed(returncode=1, stdout="HF_TOKEN: hf_secret", stderr="boom"),
            ),
            pytest.raises(click.ClickException) as exc,
        ):
            _predeploy.chart_image_refs(tmp_path, release="r", namespace="n")
        assert "boom" in str(exc.value)
        assert "hf_secret" not in str(exc.value)


# ---------------------------------------------------------------------------
# _normalize_ctr_ref
# ---------------------------------------------------------------------------


class TestNormalizeCtrRef:
    @pytest.mark.parametrize(
        "ref,expected",
        [
            ("redis:7", "docker.io/library/redis:7"),
            ("vllm/vllm-openai@sha256:abc", "docker.io/vllm/vllm-openai@sha256:abc"),
            ("filebrowser/filebrowser:v2", "docker.io/filebrowser/filebrowser:v2"),
            ("ghcr.io/sddcinfo/autosre-proxy:2.0.0", "ghcr.io/sddcinfo/autosre-proxy:2.0.0"),
            ("localhost:5000/img:1", "localhost:5000/img:1"),
        ],
    )
    def test_normalization(self, ref: str, expected: str) -> None:
        assert _predeploy._normalize_ctr_ref(ref) == expected


# ---------------------------------------------------------------------------
# ctr_pull_image
# ---------------------------------------------------------------------------


class TestCtrPullImage:
    def test_present_is_a_noop(self) -> None:
        with (
            patch("meeting_scribe.k3s._predeploy._crictl_image_exists", return_value=True),
            patch("meeting_scribe.k3s._predeploy.subprocess.run") as run,
        ):
            ok, detail = _predeploy.ctr_pull_image("vllm/vllm-openai:0.22.0")
        assert ok and detail == "present"
        run.assert_not_called()

    def test_passed_deadline_skips_pull(self) -> None:
        import time

        with (
            patch("meeting_scribe.k3s._predeploy._crictl_image_exists", return_value=False),
            patch("meeting_scribe.k3s._predeploy.subprocess.run") as run,
        ):
            ok, _ = _predeploy.ctr_pull_image("x/y:1", deadline=time.monotonic() - 1)
        assert not ok
        run.assert_not_called()

    def test_retries_then_succeeds(self) -> None:
        with (
            patch("meeting_scribe.k3s._predeploy._crictl_image_exists", return_value=False),
            patch("meeting_scribe.k3s._predeploy.time.sleep"),
            patch(
                "meeting_scribe.k3s._predeploy.subprocess.run",
                side_effect=[_completed(returncode=1, stderr="net"), _completed(returncode=0)],
            ) as run,
        ):
            ok, detail = _predeploy.ctr_pull_image("x/y:1", attempts=2, per_image_timeout=5)
        assert ok and detail == "pulled"
        assert run.call_count == 2

    def test_permanent_error_fails_fast_without_retry(self) -> None:
        # A 403 (private/missing image) must not burn all attempts; fail on attempt 1.
        with (
            patch("meeting_scribe.k3s._predeploy._crictl_image_exists", return_value=False),
            patch("meeting_scribe.k3s._predeploy.time.sleep") as slept,
            patch(
                "meeting_scribe.k3s._predeploy.subprocess.run",
                side_effect=[_completed(returncode=1, stderr="403 Forbidden: denied")],
            ) as run,
        ):
            ok, detail = _predeploy.ctr_pull_image("ghcr.io/x/y:1", attempts=4)
        assert not ok
        assert run.call_count == 1  # no retries on a permanent error
        assert "permanent" in detail
        slept.assert_not_called()

    def test_transient_error_backs_off_between_attempts(self) -> None:
        with (
            patch("meeting_scribe.k3s._predeploy._crictl_image_exists", return_value=False),
            patch("meeting_scribe.k3s._predeploy.time.sleep") as slept,
            patch(
                "meeting_scribe.k3s._predeploy.subprocess.run",
                side_effect=[
                    _completed(returncode=1, stderr="dial tcp: lookup ghcr.io: Try again"),
                    _completed(returncode=0),
                ],
            ),
        ):
            ok, _ = _predeploy.ctr_pull_image("x/y:1", attempts=3)
        assert ok
        slept.assert_called()  # backed off before the successful retry


# ---------------------------------------------------------------------------
# pull_refs: strict vs best-effort
# ---------------------------------------------------------------------------


class TestPullRefs:
    def test_strict_raises_listing_unpulled(self) -> None:
        with (
            patch(
                "meeting_scribe.k3s._predeploy.ctr_pull_image",
                side_effect=[(True, "present"), (False, "net down")],
            ),
            pytest.raises(click.ClickException) as exc,
        ):
            _predeploy.pull_refs(["a:1", "b:2"], strict=True)
        assert "b:2" in str(exc.value)
        assert "a:1" not in str(exc.value)

    def test_best_effort_does_not_raise(self) -> None:
        with patch(
            "meeting_scribe.k3s._predeploy.ctr_pull_image", return_value=(False, "net down")
        ):
            assert _predeploy.pull_refs(["a:1"], strict=False) is False

    def test_forwards_attempts_timeout_deadline(self) -> None:
        with patch(
            "meeting_scribe.k3s._predeploy.ctr_pull_image", return_value=(True, "pulled")
        ) as pull:
            _predeploy.pull_refs(
                ["a:1"], strict=True, attempts=3, per_image_timeout=999, deadline=123.0
            )
        _, kwargs = pull.call_args
        assert kwargs == {"attempts": 3, "per_image_timeout": 999, "deadline": 123.0}


# ---------------------------------------------------------------------------
# _ensure_release_unwedged
# ---------------------------------------------------------------------------


class TestEnsureReleaseUnwedged:
    def _run_with_status(self, status_json: str, returncode: int = 0):
        recover_uninstall = MagicMock()
        recover_rollback = MagicMock(return_value=True)
        with (
            patch(
                "meeting_scribe.k3s._core.subprocess.run",
                return_value=_completed(returncode=returncode, stdout=status_json),
            ),
            patch("meeting_scribe.k3s._core._last_deployed_revision", return_value=3),
            patch("meeting_scribe.k3s._core._helm_recover_rollback", recover_rollback),
            patch("meeting_scribe.k3s._core._helm_recover_uninstall", recover_uninstall),
        ):
            _core._ensure_release_unwedged("autosre", "autosre")
        return recover_rollback, recover_uninstall

    def test_pending_upgrade_rolls_back(self) -> None:
        rollback, uninstall = self._run_with_status('{"info": {"status": "pending-upgrade"}}')
        rollback.assert_called_once_with("autosre", "autosre", 3)
        uninstall.assert_not_called()

    def test_pending_install_uninstalls(self) -> None:
        rollback, uninstall = self._run_with_status('{"info": {"status": "pending-install"}}')
        uninstall.assert_called_once()
        rollback.assert_not_called()

    def test_deployed_is_noop(self) -> None:
        rollback, uninstall = self._run_with_status('{"info": {"status": "deployed"}}')
        rollback.assert_not_called()
        uninstall.assert_not_called()

    def test_absent_release_is_noop(self) -> None:
        rollback, uninstall = self._run_with_status("", returncode=1)
        rollback.assert_not_called()
        uninstall.assert_not_called()


# ---------------------------------------------------------------------------
# resolve_deploy_inputs: sanitized, token-safe render args
# ---------------------------------------------------------------------------


class TestResolveDeployInputs:
    def test_autosre_discovery_disables_preempt(self) -> None:
        # Image discovery renders the autosre chart with preempt OFF: the preempt
        # template hard-fails without its --set-file patch (deploy-path only) and
        # carries no images, so disabling it lets `helm template` succeed without
        # changing the discovered image set. Was [] - that empty render is exactly
        # what made the customer-box `images-pull` fail (2026-06-12).
        inputs = resolve_deploy_inputs("autosre")
        assert isinstance(inputs, DeployInputs)
        assert inputs.render_args == ["--set", "vllm.preempt.enabled=false"]
        assert inputs.namespace == "autosre"

    def test_meeting_scribe_diarization_uses_redacted_token(self) -> None:
        inputs = resolve_deploy_inputs("meeting-scribe", enable_diarization=True)
        assert "--set" in inputs.render_args
        assert "pyannote.enabled=true" in inputs.render_args
        assert "huggingface.token=REDACTED" in inputs.render_args
        # No real token value can appear - discovery never sees one.
        assert not any("hf_" in a for a in inputs.render_args)

    def test_meeting_scribe_no_diarization_is_minimal(self) -> None:
        inputs = resolve_deploy_inputs("meeting-scribe")
        assert inputs.render_args == []


# ---------------------------------------------------------------------------
# images-pull command: aggregate + dedupe + ONE shared deadline
# ---------------------------------------------------------------------------


class TestImagesPullCommand:
    def test_registered(self) -> None:
        assert "images-pull" in cli.commands["k3s"].commands

    def test_stack_all_single_pull_with_shared_deadline(self, tmp_path) -> None:
        def fake_inputs(stack, **kw):
            return DeployInputs(stack, stack, stack, tmp_path, [])

        # autosre + meeting-scribe each surface refs, with one overlapping ref.
        ref_lists = [["vllm:1", "proxy:1"], ["vllm:1", "tts:1"]]
        pull = MagicMock(return_value=True)
        with (
            patch("meeting_scribe.cli.k3s.resolve_deploy_inputs", side_effect=fake_inputs),
            patch("meeting_scribe.k3s._predeploy.chart_image_refs", side_effect=ref_lists),
            patch("meeting_scribe.k3s._predeploy.pull_refs", pull),
        ):
            result = CliRunner().invoke(cli, ["k3s", "images-pull", "--stack", "all"])
        assert result.exit_code == 0, result.output
        pull.assert_called_once()
        refs_arg, kwargs = pull.call_args.args, pull.call_args.kwargs
        # deduped union, order preserved (autosre first).
        assert refs_arg[0] == ["vllm:1", "proxy:1", "tts:1"]
        assert kwargs["strict"] is True
        assert isinstance(kwargs["deadline"], float)

    def test_forwards_diarization_flag(self, tmp_path) -> None:
        seen = {}

        def fake_inputs(stack, **kw):
            seen[stack] = kw
            return DeployInputs(stack, stack, stack, tmp_path, [])

        with (
            patch("meeting_scribe.cli.k3s.resolve_deploy_inputs", side_effect=fake_inputs),
            patch("meeting_scribe.k3s._predeploy.chart_image_refs", return_value=["x:1"]),
            patch("meeting_scribe.k3s._predeploy.pull_refs", return_value=True),
        ):
            result = CliRunner().invoke(
                cli, ["k3s", "images-pull", "--stack", "meeting-scribe", "--enable-diarization"]
            )
        assert result.exit_code == 0, result.output
        assert seen["meeting-scribe"]["enable_diarization"] is True
