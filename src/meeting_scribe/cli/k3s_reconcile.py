"""``meeting-scribe k3s pod-reconcile-boot`` - heal reboot-zombie GPU backends.

A thin click wrapper over ``meeting_scribe.k3s._reconcile``. Two scopes
(``meeting-scribe`` trio, ``autosre`` 35B) run from two systemd units. Neither
orders before meeting-scribe.service (that front-end is a delladmin USER unit,
uncrossable from a system unit); the front-end covers its own readiness, and
these units exist for the wedge it cannot: a lost-sandbox pod that needs a
delete. The watch loop deletes wedged pods and re-checks until the scope's
backends are Ready or the window elapses, which is what makes a reboot self-heal
hands-off (it catches a late zombie and re-deletes a pod that re-crashes on the
cold GPU).
"""

from __future__ import annotations

import subprocess
import tempfile
import time
from pathlib import Path

import click

from meeting_scribe.cli.k3s import k3s
from meeting_scribe.k3s import _reconcile

# The two boot-reconcile units: the meeting-scribe trio and the autosre 35B
# follow-on. Neither orders before meeting-scribe.service (cross-manager).
_RECONCILE_UNITS = (
    "meeting-scribe-pod-reconcile.service",
    "meeting-scribe-pod-reconcile-autosre.service",
)

# Hard internal deadline slack handed to a pass that straddles the watch window.
# Worst case for one final pass is ~40s to list the scope's pods plus 3 backends
# x a 60s graceful-delete timeout, plus one ~65s over-deadline preflight
# iteration. The unit is Type=exec, so nothing external SIGTERMs the process; this
# bound is what keeps the watch loop finite once the watch deadline is crossed
# mid-pass (past it, remaining deletes are skipped rather than silently truncated).
_PASS_SLACK_S = 285


@k3s.command(name="pod-reconcile-boot")
@click.option(
    "--apply",
    "apply_changes",
    is_flag=True,
    help="Actually delete the selected stuck pods. Default is dry-run (log only).",
)
@click.option(
    "--scope",
    type=click.Choice(_reconcile.SCOPES),
    default="meeting-scribe",
    show_default=True,
    help="Which backends to heal: the meeting-scribe trio, or the autosre 35B.",
)
@click.option(
    "--watch",
    "watch_s",
    default=0.0,
    show_default=True,
    type=float,
    help="With --apply, keep healing until the scope is Ready or this many seconds elapse (0 = single pass).",
)
@click.option(
    "--interval", default=20.0, show_default=True, type=float, help="Seconds between watch cycles."
)
@click.option(
    "--min-age-lost",
    default=_reconcile.DEFAULT_MIN_AGE_LOST_S,
    show_default=True,
    type=float,
    help="Grace (s) before deleting a lost/crash pod.",
)
@click.option(
    "--min-age-pending",
    default=_reconcile.DEFAULT_MIN_AGE_PENDING_S,
    show_default=True,
    type=float,
    help="Grace (s) before deleting a generic Pending pod (a young one is normal).",
)
@click.option(
    "--api-wait",
    default=180,
    show_default=True,
    type=int,
    help="Seconds to wait for the cluster to become usable before giving up (best effort).",
)
def pod_reconcile_boot(
    apply_changes: bool,
    scope: str,
    watch_s: float,
    interval: float,
    min_age_lost: float,
    min_age_pending: float,
    api_wait: int,
) -> None:
    """Heal reboot-zombie GPU backends: delete wedged pods until the scope is Ready.

    \b
    Scoped + safe: only the explicit backend allowlist
    (meeting-scribe vllm-asr/tts/pyannote, or the autosre 35B vllm-local) is ever
    touched, and only in genuinely-wedged states (Unknown/CrashLoop/old-Pending),
    so a healthy or warm backend is never deleted. Defaults to DRY-RUN; pass
    --apply to delete. Honors SCRIBE_DEV_NO_BACKEND_RECOVERY.
    """
    from meeting_scribe.runtime.gpu_admission import dev_no_backend_recovery

    if dev_no_backend_recovery():
        click.echo(
            "SCRIBE_DEV_NO_BACKEND_RECOVERY set - declining to reconcile shared backend pods."
        )
        return

    # Preflight and the expected-backend read are ONE loop against --api-wait.
    # After=k3s only orders after the unit STARTS, not after the cluster is
    # usable, and the deploy read flaps while the apiserver settles. Keep looping
    # until the cluster is ready for the scope AND expected_components returns a
    # confirmed answer (None means the read could not be trusted; retry). A failed
    # read that reads as "empty" is what silently no-op'd the 2026-07-08 boot-heal,
    # so on a blown deadline raise (exit 1) instead of healing a phantom cluster;
    # systemd Restart=on-failure retries the unit once the apiserver is readable.
    deadline = time.monotonic() + max(0, api_wait)
    expected: set[str] | None = None
    while True:
        if _reconcile.cluster_ready_for(scope):
            expected = _reconcile.expected_components(scope)
            if expected is not None:
                break
        if time.monotonic() >= deadline:
            raise click.ClickException(
                f"cluster not readable for scope={scope} after {api_wait}s "
                "(API, node, namespace, or deployment reads kept failing) - no heal attempted."
            )
        time.sleep(3)

    if not expected:
        click.echo(
            f"scope={scope}: no enabled backends (confirmed read; absent or scaled to 0) "
            "- nothing to reconcile."
        )
        return

    # Dry-run is a single reporting pass (watching without deleting is pointless).
    if not apply_changes:
        _one_pass(scope, min_age_lost, min_age_pending, apply_changes=False, prev=set())
        return

    # Apply: watch until the scope is Ready or the window elapses, escalating to
    # force-delete a pod that is still present a cycle after a graceful delete.
    # Anchor "Ready" to a post-boot start so the very first pass cannot exit on a
    # pre-reboot zombie's stale Running status (the boot-heal that ran at +7s and
    # reported "all Ready" while the pods were actually lost-sandbox zombies).
    boot_epoch = _reconcile._host_boot_epoch()
    watch_deadline = time.monotonic() + max(0.0, watch_s)
    prev: set[str] = set()
    while True:
        items = _reconcile.list_scope_pods(scope)
        if _reconcile.backends_ready(items, expected=expected, min_started_epoch=boot_epoch):
            click.secho(
                f"scope={scope}: all expected backends Ready ({sorted(expected)}).", fg="green"
            )
            return
        prev = _one_pass(
            scope,
            min_age_lost,
            min_age_pending,
            apply_changes=True,
            prev=prev,
            items=items,
            hard_cutoff=watch_deadline + _PASS_SLACK_S,
        )
        if watch_s <= 0 or time.monotonic() >= watch_deadline:
            click.echo(
                f"scope={scope}: watch window elapsed; backends not all Ready (best effort)."
            )
            return
        time.sleep(interval)


def _one_pass(
    scope: str,
    min_age_lost: float,
    min_age_pending: float,
    *,
    apply_changes: bool,
    prev: set[str],
    items: list[dict] | None = None,
    hard_cutoff: float | None = None,
) -> set[str]:
    """List + select + (delete) one cycle. Returns the names targeted this cycle.

    ``hard_cutoff`` (a ``time.monotonic`` deadline) bounds a pass that straddles
    the watch window: once it is exceeded the remaining deletes are SKIPPED, and
    named in the log so nothing is silently truncated, keeping the Type=exec
    process finite even though nothing external would kill it.
    """
    if items is None:
        items = _reconcile.list_scope_pods(scope)
    targets = _reconcile.select_stuck_pods(
        items,
        now=time.time(),
        scope=scope,
        min_age_lost_s=min_age_lost,
        min_age_pending_s=min_age_pending,
    )
    if not targets:
        if not apply_changes:
            click.echo(f"scope={scope}: no stuck backend pods - nothing to reconcile.")
        return set()
    mode = "DELETING" if apply_changes else "DRY-RUN (would delete)"
    click.secho(
        f"=== pod-reconcile-boot scope={scope}: {len(targets)} stuck [{mode}] ===", bold=True
    )
    for i, t in enumerate(targets):
        click.echo(
            f"  {t.namespace}/{t.name} ({t.component}, {t.category}, age={t.age_s:.0f}s): {t.reason}"
        )
        if apply_changes:
            if hard_cutoff is not None and time.monotonic() >= hard_cutoff:
                skipped = [s.name for s in targets[i:]]
                click.echo(
                    f"    hard deadline reached; skipping {len(skipped)} remaining "
                    f"delete(s): {skipped}"
                )
                break
            # Escalate to force only if this exact pod survived a prior graceful
            # delete (still here a cycle later); a lost pod force-deletes anyway.
            ok, detail = _reconcile.delete_pod(t, force=(t.name in prev))
            click.echo(f"    delete: {'ok' if ok else 'FAILED'} ({detail})")
    if not apply_changes:
        click.echo("Dry-run: pass --apply to delete these so their Deployments recreate them.")
    return {t.name for t in targets}


@k3s.command(name="install-reconcile-service")
def install_reconcile_service() -> None:
    """Install + enable both boot pod-reconcile units (idempotent).

    Renders the shipped unit templates to the operator account, installs them to
    /etc/systemd/system, and enables them so they run on the next boot. Safe to
    re-run (a fresh provision wires it up the same way).
    """
    from meeting_scribe.cli.kiosk import _operator_identity

    src_dir = Path(__file__).resolve().parents[3] / "provisioning" / "systemd"
    operator, _uid = _operator_identity()
    for unit in _RECONCILE_UNITS:
        src = src_dir / unit
        if not src.exists():
            raise click.ClickException(f"unit template missing: {src}")
        rendered = src.read_text().replace("@SERVICE_USER@", operator)
        with tempfile.NamedTemporaryFile("w", delete=False, suffix=".service") as fh:
            fh.write(rendered)
            staged = Path(fh.name)
        try:
            subprocess.run(  # noqa: S603
                ["sudo", "install", "-m", "0644", str(staged), f"/etc/systemd/system/{unit}"],  # noqa: S607
                check=True,
            )
        finally:
            staged.unlink(missing_ok=True)
        click.secho(f"  installed {unit}", fg="green")
    subprocess.run(["sudo", "systemctl", "daemon-reload"], check=True)  # noqa: S607
    for unit in _RECONCILE_UNITS:
        subprocess.run(["sudo", "systemctl", "enable", unit], check=True)  # noqa: S603, S607
        click.secho(f"  enabled {unit}", fg="green")
    click.secho("Boot pod-reconcile units installed + enabled.", fg="green", bold=True)
