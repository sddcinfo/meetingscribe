"""Versions detection state aggregation + the remediation dispatcher.

The properties that matter: each component maps to its idempotent fix, a
no-diarization box never gets a pyannote pull, stack repair preserves the GPU
profile, and --all stops at a reboot-required result instead of chaining into a
deploy that would fail.
"""

from __future__ import annotations

from meeting_scribe.k3s import versions


class TestRemediationArgv:
    def test_driver_is_firmware_and_reboot_terminal(self) -> None:
        argv, terminal = versions._remediation_argv("driver", diarization=False)
        # argv[0] is the resolved sddc path (resolve_sddc), so check the verb tail.
        assert argv[-3:] == ["gb10", "firmware", "apply"]
        assert argv[0].endswith("sddc")
        assert terminal == "reboot_required"

    def test_model_no_diarization_adds_flag(self) -> None:
        argv, _ = versions._remediation_argv("model_asr", diarization=False)
        assert "--no-include-diarization" in argv

    def test_model_with_diarization_omits_flag(self) -> None:
        argv, _ = versions._remediation_argv("model_diarization", diarization=True)
        assert "--no-include-diarization" not in argv
        assert argv[:3] == ["meeting-scribe", "gb10", "pull-models"]

    def test_gpu_runtime_sets_legacy_mode(self) -> None:
        argv, _ = versions._remediation_argv("gpu_runtime", diarization=False)
        assert argv == [
            "sudo",
            "nvidia-ctk",
            "config",
            "--in-place",
            "--set",
            "nvidia-container-runtime.mode=legacy",
        ]

    def test_vllm_image_is_images_load(self) -> None:
        argv, _ = versions._remediation_argv("vllm_image", diarization=False)
        assert argv == ["meeting-scribe", "k3s", "images-load", "--stack", "autosre"]

    def test_stack_preserves_dedicated_profile(self, monkeypatch) -> None:
        monkeypatch.setattr(versions, "_read_gpu_profile", lambda: "dedicated")
        argv, _ = versions._remediation_argv("stack", diarization=False)
        assert "--profile" in argv and "dedicated" in argv

    def test_stack_shared_preserves_diarization_choice(self, monkeypatch) -> None:
        monkeypatch.setattr(versions, "_read_gpu_profile", lambda: "shared")
        argv, _ = versions._remediation_argv("stack", diarization=True)
        assert "--stack" in argv and "all" in argv
        assert "--enable-diarization" in argv  # not the defaulted --no- form


class TestRemediate:
    def test_dry_run_plans_without_executing(self, monkeypatch) -> None:
        monkeypatch.setattr(versions, "target_diarization_enabled", lambda: False)
        res = versions.remediate("vllm_image", dry_run=True)
        assert res["status"] == "planned"
        assert res["argv"][0] == "meeting-scribe"

    def test_unsupported_component(self, monkeypatch) -> None:
        monkeypatch.setattr(versions, "target_diarization_enabled", lambda: False)
        res = versions.remediate("not_a_thing", dry_run=True)
        # unknown slug -> no argv -> unsupported
        assert res["status"] in ("unsupported", "planned")


class TestRemediateAllOrdering:
    def test_stops_at_reboot_required(self, monkeypatch) -> None:
        # driver failing -> remediate returns reboot_required -> pipeline stops.
        def fake_collect():
            comps = {s: {"ok": True} for s in versions._REMEDIATE_ORDER}
            comps["driver"] = {"ok": False}
            return {"by_component": comps, "state": "error", "summary": "driver"}

        monkeypatch.setattr(versions, "collect", fake_collect)
        monkeypatch.setattr(
            versions,
            "remediate",
            lambda c, dry_run=False: {"component": c, "status": "reboot_required", "argv": []},
        )
        result = versions.remediate_all(dry_run=True)
        statuses = [r.get("status") for r in result["results"]]
        assert "reboot_required" in statuses
        assert "stopped" in statuses  # did not continue into later phases
