"""Reboot-zombie reconcile: scoped selection, per-state delete, and the watch loop.

The crux is scope + safety: the selector picks a genuinely-wedged backend pod
(meeting-scribe trio, or the autosre 35B) and NEVER a healthy one or a non-
allowlisted pod. The boot watch loop keeps deleting and re-checking until the
scope's backends are Ready, which is what makes a reboot self-heal hands-off.
"""

from __future__ import annotations

import datetime
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

from meeting_scribe.cli import cli
from meeting_scribe.k3s import _reconcile

NOW = 1_900_000_000.0


def _ts(age_s: float) -> str:
    dt = datetime.datetime.fromtimestamp(NOW - age_s, tz=datetime.UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _pod(
    name: str,
    *,
    namespace: str = "meeting-scribe",
    component: str | None = None,
    instance: str = "meeting-scribe",
    phase: str = "Running",
    ready: bool = True,
    waiting_reason: str | None = None,
    restart_count: int = 0,
    last_exit: int | None = None,
    age_s: float = 1000.0,
    deletion: bool = False,
) -> dict:
    labels: dict[str, str] = {"app.kubernetes.io/instance": instance}
    if component is not None:
        labels["app.kubernetes.io/component"] = component
    meta: dict = {"name": name, "namespace": namespace, "labels": labels}
    if deletion:
        meta["deletionTimestamp"] = _ts(0)
    cs: dict = {"name": name, "ready": ready, "restartCount": restart_count, "state": {}}
    if waiting_reason is not None:
        cs["state"] = {"waiting": {"reason": waiting_reason}}
    if last_exit is not None:
        cs["lastState"] = {"terminated": {"exitCode": last_exit}}
    return {
        "metadata": meta,
        "status": {"phase": phase, "startTime": _ts(age_s), "containerStatuses": [cs]},
    }


def _trio(*, ready: bool) -> list[dict]:
    return [
        _pod(f"meeting-scribe-{c}-x", component=c, ready=ready, phase="Running")
        for c in ("vllm-asr", "tts", "pyannote")
    ]


def _autosre(name: str = "autosre-vllm-local-x", **kw) -> dict:
    kw.setdefault("namespace", "autosre")
    kw.setdefault("instance", "autosre")
    kw.setdefault("component", "vllm-local")
    return _pod(name, **kw)


def _names(targets) -> set[str]:
    return {t.name for t in targets}


def _select(items, scope="meeting-scribe"):
    return _reconcile.select_stuck_pods(items, now=NOW, scope=scope)


# --- allowlist + classification -------------------------------------------


def test_match_backend_allowlist():
    assert _reconcile.match_backend(_pod("a", component="pyannote")).component == "pyannote"
    assert _reconcile.match_backend(_autosre()).scope == "autosre"
    # never: a non-vllm autosre pod, wrong namespace, or unknown component
    assert _reconcile.match_backend(_autosre(component="orchestrator")) is None
    assert _reconcile.match_backend(_pod("a", namespace="kube-system", component="tts")) is None
    assert _reconcile.match_backend(_pod("a", component="redis")) is None
    assert _reconcile.match_backend(_pod("a", component="tts", instance="someone-else")) is None


def test_stuck_categories():
    assert _reconcile._stuck(_pod("a", component="tts", phase="Unknown"))[0] == "lost"
    assert _reconcile._stuck(_pod("a", component="tts", phase="Failed"))[0] == "lost"
    assert (
        _reconcile._stuck(
            _pod(
                "a",
                component="tts",
                phase="Running",
                ready=False,
                waiting_reason="CrashLoopBackOff",
            )
        )[0]
        == "crash"
    )
    # cold-start crash before CrashLoopBackOff is set: high restarts + nonzero exit
    assert (
        _reconcile._stuck(
            _pod(
                "a",
                component="vllm-asr",
                phase="Running",
                ready=False,
                restart_count=4,
                last_exit=1,
            )
        )[0]
        == "crash"
    )
    assert _reconcile._stuck(_pod("a", component="tts", phase="Pending"))[0] == "pending"
    # healthy + terminating are never wedged
    assert _reconcile._stuck(_pod("a", component="tts", phase="Running", ready=True)) is None
    assert _reconcile._stuck(_pod("a", component="tts", phase="Unknown", deletion=True)) is None


# --- per-state min-age -----------------------------------------------------


def test_fresh_pending_not_deleted_but_old_pending_is():
    fresh = _pod("p", component="tts", phase="Pending", ready=False, age_s=30)
    old = _pod("p2", component="pyannote", phase="Pending", ready=False, age_s=400)
    assert _names(_select([fresh])) == set()  # young Pending is normal scheduling
    assert _names(_select([old])) == {"p2"}


def test_crash_uses_short_grace():
    young = _pod(
        "c",
        component="vllm-asr",
        phase="Running",
        ready=False,
        waiting_reason="CrashLoopBackOff",
        age_s=20,
    )
    older = _pod(
        "c2",
        component="vllm-asr",
        phase="Running",
        ready=False,
        waiting_reason="CrashLoopBackOff",
        age_s=60,
    )
    assert _names(_select([young])) == set()  # under the 45s lost/crash grace
    assert _names(_select([older])) == {"c2"}


def test_healthy_backend_never_selected():
    assert _select(_trio(ready=True)) == []
    assert _select([_autosre(ready=True)], scope="autosre") == []


# --- scope isolation -------------------------------------------------------


def test_scope_isolation():
    items = [
        _pod("meeting-scribe-tts-x", component="tts", phase="Unknown"),
        _autosre(phase="Unknown"),
    ]
    assert _names(_select(items, "meeting-scribe")) == {"meeting-scribe-tts-x"}
    assert _names(_select(items, "autosre")) == {"autosre-vllm-local-x"}


# --- delete strategy -------------------------------------------------------


def _delete_args(target, **kw):
    calls = []

    def fake(args, *, timeout):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "deleted", "")

    with patch.object(_reconcile, "_kubectl", fake):
        _reconcile.delete_pod(target, **kw)
    return calls[0]


def test_delete_force_for_lost_graceful_for_crash():
    lost = _select([_pod("l", component="tts", phase="Unknown")])[0]
    crash = _select(
        [
            _pod(
                "c",
                component="vllm-asr",
                phase="Running",
                ready=False,
                waiting_reason="CrashLoopBackOff",
                age_s=60,
            )
        ]
    )[0]
    assert "--force" in _delete_args(lost) and "--grace-period=0" in _delete_args(lost)
    cargs = _delete_args(crash)
    assert "--force" not in cargs and "--grace-period=20" in cargs
    assert "--force" in _delete_args(crash, force=True)  # escalation


# --- dynamic ready set -----------------------------------------------------


def test_backends_ready_dynamic_expected():
    trio = {"vllm-asr", "tts", "pyannote"}
    assert _reconcile.backends_ready(_trio(ready=True), expected=trio) is True
    assert _reconcile.backends_ready(_trio(ready=False), expected=trio) is False
    assert _reconcile.backends_ready([], expected=set()) is True  # nothing expected
    assert (
        _reconcile.backends_ready([_pod("t", component="tts", ready=True)], expected={"tts"})
        is True
    )


# --- expected_components: fail-open absence detection ----------------------


def _fake_kubectl(*, returncode=0, stdout="", raises=False):
    def fake(args, *, timeout):
        if raises:
            raise subprocess.SubprocessError("boom")
        return subprocess.CompletedProcess(args, returncode, stdout, "")

    return fake


def _deploy_json(replicas: int) -> str:
    return json.dumps(
        {
            "items": [
                {"metadata": {"name": f"meeting-scribe-{c}"}, "spec": {"replicas": replicas}}
                for c in ("vllm-asr", "tts", "pyannote")
            ]
        }
    )


def test_expected_components_kubectl_raises_is_none():
    with patch.object(_reconcile, "_kubectl", _fake_kubectl(raises=True)):
        assert _reconcile.expected_components("meeting-scribe") is None


def test_expected_components_nonzero_rc_is_none():
    with patch.object(_reconcile, "_kubectl", _fake_kubectl(returncode=1)):
        assert _reconcile.expected_components("meeting-scribe") is None


def test_expected_components_garbage_json_is_none():
    with patch.object(_reconcile, "_kubectl", _fake_kubectl(stdout="{not valid json")):
        assert _reconcile.expected_components("meeting-scribe") is None


def test_expected_components_empty_items_is_confirmed_empty():
    with patch.object(_reconcile, "_kubectl", _fake_kubectl(stdout='{"items": []}')):
        assert _reconcile.expected_components("meeting-scribe") == set()


def test_expected_components_replicas_zero_is_confirmed_empty():
    # A scaled-to-0 deployment is a CONFIRMED empty read, not an unreadable one.
    with patch.object(_reconcile, "_kubectl", _fake_kubectl(stdout=_deploy_json(0))):
        assert _reconcile.expected_components("meeting-scribe") == set()


def test_expected_components_replicas_one_is_component_set():
    with patch.object(_reconcile, "_kubectl", _fake_kubectl(stdout=_deploy_json(1))):
        assert _reconcile.expected_components("meeting-scribe") == {"vllm-asr", "tts", "pyannote"}


# --- CLI watch loop --------------------------------------------------------


def _run(args, *, pods_seq, expected, deleted, scope_ready=True, monotonic=None):
    seq = list(pods_seq)

    def fake_list(scope):
        return seq.pop(0) if len(seq) > 1 else seq[0]

    def fake_delete(target, *, force=False, timeout=60):
        deleted.append((target.name, force))
        return True, "deleted"

    # ``expected`` is either a constant set (returned, copied, every call) or a
    # list of per-call results (sets and/or None) consumed side_effect-style, so a
    # test can drive the None-retry path of the merged preflight loop.
    exp_list = list(expected) if isinstance(expected, list) else [expected]

    def fake_expected(scope):
        val = exp_list.pop(0) if len(exp_list) > 1 else exp_list[0]
        return None if val is None else set(val)

    mono = monotonic if monotonic is not None else range(0, 100000, 5)

    with (
        patch.object(_reconcile, "cluster_ready_for", lambda s: scope_ready),
        patch.object(_reconcile, "expected_components", fake_expected),
        patch.object(_reconcile, "list_scope_pods", fake_list),
        patch.object(_reconcile, "delete_pod", fake_delete),
        patch("meeting_scribe.cli.k3s_reconcile.time.sleep", lambda *_: None),
        patch("meeting_scribe.cli.k3s_reconcile.time.monotonic", side_effect=mono),
        patch("meeting_scribe.cli.k3s_reconcile.time.time", lambda: NOW),
        patch("meeting_scribe.runtime.gpu_admission.dev_no_backend_recovery", lambda: False),
    ):
        return CliRunner().invoke(cli, ["k3s", "pod-reconcile-boot", *args])


def test_watch_heals_trio_until_ready():
    deleted: list = []
    res = _run(
        ["--apply", "--scope", "meeting-scribe", "--watch", "120", "--min-age-lost", "0"],
        pods_seq=[
            [_pod("meeting-scribe-vllm-asr-x", component="vllm-asr", phase="Unknown")]
            + _trio(ready=False)[1:],
            _trio(ready=True),
        ],
        expected={"vllm-asr", "tts", "pyannote"},
        deleted=deleted,
    )
    assert res.exit_code == 0, res.output
    assert "meeting-scribe-vllm-asr-x" in {n for n, _ in deleted}
    assert "all expected backends Ready" in res.output


def test_autosre_scope_heals_late_crash():
    # 35B still CrashLooping after the trio is ready: the autosre scope keeps
    # deleting it until it comes up (the live "ASR needs a 2nd delete").
    deleted: list = []
    res = _run(
        ["--apply", "--scope", "autosre", "--watch", "200", "--min-age-lost", "0"],
        pods_seq=[
            [_autosre(phase="Running", ready=False, waiting_reason="CrashLoopBackOff", age_s=60)],
            [_autosre(phase="Running", ready=False, waiting_reason="CrashLoopBackOff", age_s=60)],
            [_autosre(ready=True)],
        ],
        expected={"vllm-local"},
        deleted=deleted,
    )
    assert res.exit_code == 0, res.output
    assert len([n for n, _ in deleted if n == "autosre-vllm-local-x"]) >= 1
    assert "all expected backends Ready" in res.output


def test_meeting_scope_exits_on_trio_ready():
    deleted: list = []
    res = _run(
        ["--apply", "--scope", "meeting-scribe", "--watch", "120"],
        pods_seq=[_trio(ready=True)],
        expected={"vllm-asr", "tts", "pyannote"},
        deleted=deleted,
    )
    assert res.exit_code == 0, res.output
    assert deleted == []
    assert "all expected backends Ready" in res.output


def test_scaled_to_zero_scope_is_noop():
    deleted: list = []
    res = _run(
        ["--apply", "--scope", "autosre", "--watch", "120"],
        pods_seq=[[]],
        expected=set(),
        deleted=deleted,
    )
    assert res.exit_code == 0, res.output
    assert "no enabled backends" in res.output
    assert deleted == []


def test_dry_run_single_pass_no_delete():
    deleted: list = []
    res = _run(
        ["--scope", "meeting-scribe"],
        pods_seq=[[_pod("meeting-scribe-tts-x", component="tts", phase="Unknown")]],
        expected={"vllm-asr", "tts", "pyannote"},
        deleted=deleted,
    )
    assert res.exit_code == 0, res.output
    assert deleted == []
    assert "DRY-RUN" in res.output


def test_expected_none_retries_then_heals():
    """The merged preflight keeps looping while expected_components returns None
    (the apiserver still settling), then heals once a confirmed set arrives. The
    fail-open path the 2026-07-08 silent no-op needed."""
    deleted: list = []
    res = _run(
        ["--apply", "--scope", "meeting-scribe", "--watch", "120", "--min-age-lost", "0"],
        pods_seq=[
            [_pod("meeting-scribe-vllm-asr-x", component="vllm-asr", phase="Unknown")]
            + _trio(ready=False)[1:],
            _trio(ready=True),
        ],
        expected=[None, None, {"vllm-asr", "tts", "pyannote"}],
        deleted=deleted,
    )
    assert res.exit_code == 0, res.output
    assert "meeting-scribe-vllm-asr-x" in {n for n, _ in deleted}
    assert "all expected backends Ready" in res.output


def test_always_none_read_exits_one_no_heal():
    # A read that never confirms must exit 1 (systemd retries), never heal blind.
    deleted: list = []
    res = _run(
        ["--apply", "--scope", "meeting-scribe", "--api-wait", "1"],
        pods_seq=[[]],
        expected=[None],
        deleted=deleted,
    )
    assert res.exit_code == 1
    assert "no heal attempted" in res.output
    assert deleted == []


def test_confirmed_empty_read_prints_no_enabled_backends():
    # None then a confirmed set(): the retry resolves to "nothing enabled", which
    # is a clean exit 0, distinct from the never-readable exit 1 above.
    deleted: list = []
    res = _run(
        ["--apply", "--scope", "autosre", "--watch", "120"],
        pods_seq=[[]],
        expected=[None, set()],
        deleted=deleted,
    )
    assert res.exit_code == 0, res.output
    assert "no enabled backends" in res.output
    assert deleted == []


def test_cluster_never_ready_exits_one_no_heal():
    deleted: list = []
    res = _run(
        ["--apply", "--scope", "meeting-scribe", "--api-wait", "1"],
        pods_seq=[[]],
        expected={"vllm-asr", "tts", "pyannote"},
        deleted=deleted,
        scope_ready=False,
    )
    assert res.exit_code == 1
    assert "no heal attempted" in res.output
    assert deleted == []


def test_internal_hard_deadline_skips_remaining_deletes():
    """A pass that straddles the watch deadline stops deleting once
    watch_deadline + _PASS_SLACK_S is exceeded; the remaining targets are named in
    the log (never silently truncated) and the watch loop exits."""
    deleted: list = []
    lost = [
        _pod(f"meeting-scribe-{c}-x", component=c, phase="Unknown", ready=False)
        for c in ("vllm-asr", "tts", "pyannote")
    ]
    res = _run(
        ["--apply", "--scope", "meeting-scribe", "--watch", "100", "--min-age-lost", "0"],
        pods_seq=[lost],
        expected={"vllm-asr", "tts", "pyannote"},
        deleted=deleted,
        # monotonic reads, in order: preflight deadline anchor, watch-deadline
        # anchor, target0 cutoff check (below cutoff -> deletes), target1 cutoff
        # check (above cutoff -> skips 1 + 2), post-pass watch-deadline check.
        monotonic=iter([0, 0, 0, 100000, 100000, 100000]),
    )
    assert res.exit_code == 0, res.output
    assert [n for n, _ in deleted] == ["meeting-scribe-vllm-asr-x"]
    assert "skipping 2 remaining" in res.output


def test_dev_no_backend_recovery_declines():
    with patch("meeting_scribe.runtime.gpu_admission.dev_no_backend_recovery", lambda: True):
        res = CliRunner().invoke(cli, ["k3s", "pod-reconcile-boot", "--apply"])
    assert res.exit_code == 0
    assert "declining" in res.output.lower()


def test_backends_ready_rejects_pre_reboot_stale_running():
    """At boot, a pod whose Running status predates the reboot must NOT count as
    Ready (the stale-zombie race the one-shot heal exited on); the watch loop must
    keep going until genuinely-fresh pods are up. Default (no gate) is unchanged."""
    trio = {"vllm-asr", "tts", "pyannote"}
    boot = NOW - 100.0  # host booted 100s ago
    stale = [_pod(f"meeting-scribe-{c}-x", component=c, ready=True, age_s=6 * 3600.0) for c in trio]
    fresh = [_pod(f"meeting-scribe-{c}-y", component=c, ready=True, age_s=30.0) for c in trio]
    assert _reconcile.backends_ready(stale, expected=trio, min_started_epoch=boot) is False
    assert _reconcile.backends_ready(fresh, expected=trio, min_started_epoch=boot) is True
    assert _reconcile.backends_ready(stale, expected=trio) is True  # no boot gate by default


def test_host_boot_epoch_parses_proc_stat(monkeypatch):
    import io

    monkeypatch.setattr(
        "builtins.open", lambda *a, **k: io.StringIO("cpu 1 2 3\nbtime 1899999000\nprocesses 42\n")
    )
    assert _reconcile._host_boot_epoch() == 1899999000.0


def test_host_boot_epoch_zero_on_error(monkeypatch):
    def _boom(*a, **k):
        raise OSError("no /proc")

    monkeypatch.setattr("builtins.open", _boom)
    assert _reconcile._host_boot_epoch() == 0.0


# --- systemd unit templates ------------------------------------------------


def test_reconcile_unit_templates_regression():
    """Both boot pod-reconcile units must be Type=exec with bounded retry, an
    explicit --api-wait, and none of the stale directives (SuccessExitStatus /
    TimeoutStartSec) that SIGTERMed a mid-flight heal on 2026-07-08."""
    sysd = Path(__file__).resolve().parents[1] / "provisioning" / "systemd"
    units = (
        "meeting-scribe-pod-reconcile.service",
        "meeting-scribe-pod-reconcile-autosre.service",
    )
    for unit in units:
        text = (sysd / unit).read_text()
        assert "Type=exec" in text, unit
        assert "Restart=on-failure" in text, unit
        assert "StartLimitBurst" in text, unit
        assert "--api-wait" in text, unit
        # Directive form (with =): the units name these in a why-comment explaining
        # their deliberate absence, so assert no active directive, not the token.
        assert "SuccessExitStatus=" not in text, unit
        assert "TimeoutStartSec=" not in text, unit
    trio = (sysd / "meeting-scribe-pod-reconcile.service").read_text()
    assert "Before=meeting-scribe.service" not in trio
    autosre = (sysd / "meeting-scribe-pod-reconcile-autosre.service").read_text()
    assert "--min-age-pending 900" in autosre
