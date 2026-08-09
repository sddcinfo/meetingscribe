"""Tests for the offline-model pre-flight added to the k3s deploy path.

The vLLM/scribe pods run HF_HUB_OFFLINE=1, so a missing or half-pulled model
must be caught BEFORE the bounded helm --wait (otherwise it collapses into an
opaque CrashLoopBackOff after the full timeout). These cover the gate logic and
the crash-classification helper, all without a live cluster or a real download.
"""

from __future__ import annotations

from pathlib import Path

import click
import pytest

from meeting_scribe.k3s import _predeploy


class TestChartVllmModelId:
    def _write_chart(self, root: Path, body: str) -> Path:
        chart = root / "autosre"
        chart.mkdir()
        (chart / "values.yaml").write_text(body)
        return chart

    def test_reads_model_id(self, tmp_path: Path) -> None:
        chart = self._write_chart(
            tmp_path,
            "vllm:\n  model:\n    id: Qwen/Qwen3.6-35B-A3B-FP8\n    gpuMemoryUtilization: '0.70'\n",
        )
        assert _predeploy.chart_vllm_model_id(chart) == "Qwen/Qwen3.6-35B-A3B-FP8"

    def test_missing_key_returns_none(self, tmp_path: Path) -> None:
        chart = self._write_chart(tmp_path, "vllm:\n  port: 8010\n")
        assert _predeploy.chart_vllm_model_id(chart) is None

    def test_missing_file_returns_none(self, tmp_path: Path) -> None:
        assert _predeploy.chart_vllm_model_id(tmp_path / "nope") is None


class TestAssertOfflineModelCached:
    def test_passes_when_snapshot_resolves(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import huggingface_hub

        monkeypatch.setattr(
            huggingface_hub, "snapshot_download", lambda **kw: "/data/huggingface/hub/snap"
        )
        # Must not raise.
        _predeploy.assert_offline_model_cached("Qwen/Qwen3.6-35B-A3B-FP8")

    def test_raises_actionable_error_when_incomplete(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import huggingface_hub

        def _boom(**kw: object) -> str:
            raise FileNotFoundError("no local snapshot for refs/main")

        monkeypatch.setattr(huggingface_hub, "snapshot_download", _boom)
        with pytest.raises(click.ClickException) as ei:
            _predeploy.assert_offline_model_cached("Qwen/Qwen3.6-35B-A3B-FP8")
        msg = ei.value.message
        assert "Qwen/Qwen3.6-35B-A3B-FP8" in msg
        assert "pull-models" in msg
        assert "HF_HUB_OFFLINE" in msg


class TestAssertGpuDriverBaseline:
    def test_passes_when_driver_ok(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "meeting_scribe.k3s._checks._check_nvidia_driver", lambda: (True, "driver version 580")
        )
        _predeploy.assert_gpu_driver_baseline()  # must not raise

    def test_hard_blocks_when_below_baseline(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "meeting_scribe.k3s._checks._check_nvidia_driver",
            lambda: (False, "driver version 560 < 580"),
        )
        with pytest.raises(click.ClickException) as ei:
            _predeploy.assert_gpu_driver_baseline()
        msg = ei.value.message
        assert "580" in msg
        assert "firmware apply" in msg or "remediate --component driver" in msg


class TestRolloutComplete:
    def _deploy(
        self, *, gen=2, observed=2, desired=1, ready=1, updated=1, total=1, avail=1
    ) -> dict:
        return {
            "kind": "Deployment",
            "metadata": {"generation": gen},
            "spec": {"replicas": desired},
            "status": {
                "observedGeneration": observed,
                "readyReplicas": ready,
                "updatedReplicas": updated,
                "replicas": total,
                "availableReplicas": avail,
            },
        }

    def test_complete_deployment(self) -> None:
        assert _predeploy._rollout_complete(self._deploy()) is True

    def test_stale_generation_not_complete(self) -> None:
        # New spec applied (gen 2) but controller still on the old generation.
        assert _predeploy._rollout_complete(self._deploy(gen=2, observed=1)) is False

    def test_not_enough_ready(self) -> None:
        assert _predeploy._rollout_complete(self._deploy(desired=2, ready=1, updated=1)) is False

    def test_leftover_old_replicas_not_complete(self) -> None:
        # updated=1 but total=2 means an old replica still lingers.
        assert _predeploy._rollout_complete(self._deploy(total=2, updated=1)) is False

    def test_statefulset_revision_mismatch(self) -> None:
        sts = {
            "kind": "StatefulSet",
            "metadata": {"generation": 1},
            "spec": {"replicas": 1},
            "status": {
                "observedGeneration": 1,
                "readyReplicas": 1,
                "updatedReplicas": 1,
                "currentRevision": "rev-old",
                "updateRevision": "rev-new",
            },
        }
        assert _predeploy._rollout_complete(sts) is False


class TestWaitForRollout:
    def test_aborts_on_crashing_pod(self, monkeypatch) -> None:
        monkeypatch.setattr(
            _predeploy, "_find_crashing_pod", lambda ns: ("vllm-x", ["vllm: CrashLoopBackOff"])
        )
        dumped = {}
        monkeypatch.setattr(
            _predeploy, "_dump_crash_log", lambda ns, name, **kw: dumped.update({"pod": name})
        )
        with pytest.raises(click.ClickException) as ei:
            _predeploy.wait_for_rollout("autosre", 30)
        assert "CrashLoopBackOff" in ei.value.message
        assert dumped["pod"] == "vllm-x"  # crash log was dumped

    def test_returns_when_all_rolled_out(self, monkeypatch) -> None:
        monkeypatch.setattr(_predeploy, "_find_crashing_pod", lambda ns: None)
        complete = {
            "kind": "Deployment",
            "metadata": {"generation": 1},
            "spec": {"replicas": 1},
            "status": {
                "observedGeneration": 1,
                "readyReplicas": 1,
                "updatedReplicas": 1,
                "replicas": 1,
                "availableReplicas": 1,
            },
        }
        monkeypatch.setattr(_predeploy, "_kubectl_json", lambda args: [complete])
        _predeploy.wait_for_rollout("autosre", 30)  # returns without raising

    def test_times_out_with_diagnostics(self, monkeypatch) -> None:
        monkeypatch.setattr(_predeploy, "_find_crashing_pod", lambda ns: None)
        monkeypatch.setattr(_predeploy, "_kubectl_json", lambda args: [])  # never complete
        monkeypatch.setattr(_predeploy, "dump_pod_diagnostics", lambda ns: None)
        with pytest.raises(click.ClickException) as ei:
            _predeploy.wait_for_rollout("autosre", 0)  # deadline already passed
        assert "did not roll out" in ei.value.message


class TestAssertGpuRuntimeReady:
    def test_passes_when_legacy(self, monkeypatch) -> None:
        monkeypatch.setattr(_predeploy, "nvidia_runtime_mode", lambda: "legacy")
        _predeploy.assert_gpu_runtime_ready()  # must not raise

    def test_blocks_when_auto_mode(self, monkeypatch) -> None:
        # auto/CDI mode -> the unresolvable management.nvidia.com/gpu=all StartError.
        monkeypatch.setattr(_predeploy, "nvidia_runtime_mode", lambda: "auto")
        with pytest.raises(click.ClickException) as ei:
            _predeploy.assert_gpu_runtime_ready()
        assert "legacy" in ei.value.message
        assert "management.nvidia.com/gpu=all" in ei.value.message

    def test_skips_when_config_absent(self, monkeypatch) -> None:
        # No runtime config yet (pre-install context): defer to the install path.
        monkeypatch.setattr(_predeploy, "nvidia_runtime_mode", lambda: None)
        _predeploy.assert_gpu_runtime_ready()  # must not raise


class TestTerminatedMessageInReasons:
    def test_starterror_message_is_surfaced(self) -> None:
        pod = {
            "status": {
                "containerStatuses": [
                    {
                        "name": "vllm-local",
                        "state": {
                            "terminated": {
                                "reason": "StartError",
                                "exitCode": 128,
                                "message": "failed to inject CDI devices: unresolvable CDI devices",
                            }
                        },
                    }
                ]
            }
        }
        reasons = _predeploy._pod_blocking_reasons(pod)
        joined = "; ".join(reasons)
        assert "StartError" in joined
        assert "exit 128" in joined
        assert "unresolvable CDI devices" in joined

    def test_crashloop_laststate_cause_is_surfaced(self) -> None:
        # The real case: current state is `waiting: CrashLoopBackOff`, the cause
        # (StartError + message) is in lastState. Both must surface so the failure
        # names itself without a manual `kubectl describe`.
        pod = {
            "status": {
                "containerStatuses": [
                    {
                        "name": "vllm-local",
                        "state": {
                            "waiting": {"reason": "CrashLoopBackOff", "message": "back-off 5m0s"}
                        },
                        "lastState": {
                            "terminated": {
                                "reason": "StartError",
                                "exitCode": 128,
                                "message": "failed to inject CDI devices: unresolvable CDI devices management.nvidia.com/gpu=all",
                            }
                        },
                    }
                ]
            }
        }
        joined = "; ".join(_predeploy._pod_blocking_reasons(pod))
        assert "CrashLoopBackOff" in joined  # the waiting symptom
        assert "last StartError" in joined  # the actual cause from lastState
        assert "exit 128" in joined
        assert "management.nvidia.com/gpu=all" in joined


class TestPodIsCrashing:
    def test_crashloop_is_crashing(self) -> None:
        assert _predeploy._pod_is_crashing(["vllm-local: CrashLoopBackOff - back-off 5m0s"])

    def test_terminated_error_is_crashing(self) -> None:
        assert _predeploy._pod_is_crashing(["vllm-local: Error"])

    def test_pending_is_not_crashing(self) -> None:
        assert not _predeploy._pod_is_crashing(["scheduling: Unschedulable insufficient gpu"])

    def test_image_pull_is_not_crashing(self) -> None:
        assert not _predeploy._pod_is_crashing(["vllm-local: ImagePullBackOff - manifest unknown"])
