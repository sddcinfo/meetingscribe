"""meeting-scribe provision - stand a fresh GB10 up from the public repos.

Runs as the ``delladmin`` operator (the bootstrap runner os.execv's this under
it). Orchestrates the whole bring-up with no private monorepo dependency:

  host-setup → pre-reqs → k3s install → (offline: images build+load) → k3s deploy
  --stack all → autosre start (translate vLLM up + warm, FIRST) → meeting-scribe
  k3s enable (ASR/TTS/DIARIZE) → AP/net-daemon bring-up → install-service +
  install-reconcile-service (boot auto-heal units) → start → validate

After success the box is OFFLINE in steady state: images are local in containerd,
pods are HF_HUB_OFFLINE, and only ``meeting-scribe upgrade`` touches the internet
again.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import click

from meeting_scribe import paths
from meeting_scribe.cli import cli, operator_ctx
from meeting_scribe.cli.host_setup import configure_host
from meeting_scribe.cli.operator_ctx import operator_command
from meeting_scribe.k3s._core import DEFAULT_DEPLOY_WAIT_TIMEOUT, PREPULL_BUDGET_S

_STATE_DIR = Path("/var/lib/meeting-scribe")
_AP_IP = "10.42.0.1"


def _step(label: str, description: str) -> None:
    click.secho(f"\n[{label}] {description}", bold=True)


def _console(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    repo = name if name != "meeting-scribe" else "meetingscribe"
    # The operator clones live under repo_root() (/data/repos) on the appliance;
    # keep ~/<repo> as a legacy fallback for older home-clone layouts.
    for base in (paths.repo_root(), Path.home()):
        venv_bin = base / repo / ".venv" / "bin" / name
        if venv_bin.exists():
            return str(venv_bin)
    return None


def _ensure_headless_user_bus() -> None:
    """Synthesize XDG_RUNTIME_DIR + DBUS for headless ``systemctl --user``.

    ``install-service`` / ``start`` drive ``systemctl --user``, which needs a
    user bus. In a non-login context (ssh command, provisioner) those env vars
    are unset and systemctl --user fails with "Failed to connect to bus". Point
    them at the operator's runtime dir (linger keeps it alive).
    """
    uid = os.getuid()
    runtime = os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    os.environ.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")


def _ensure_state_dir() -> None:
    """Create the host state dir owned by the operator (mirrors the dropbox/proxy)."""
    if _STATE_DIR.exists():
        return
    user = Path.home().name
    r = subprocess.run(  # noqa: S603
        ["sudo", "install", "-d", "-m", "0700", "-o", user, "-g", user, str(_STATE_DIR)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode != 0:
        click.secho(
            f"  WARNING: could not create {_STATE_DIR}: {r.stderr.strip()[:200]}", fg="yellow"
        )
    else:
        click.echo(f"  {_STATE_DIR} created (owner {user}).")


def _run(argv: list[str], timeout: int = 1800) -> None:
    click.echo(f"  $ {' '.join(argv)}")
    r = subprocess.run(argv, timeout=timeout, check=False)  # noqa: S603
    if r.returncode != 0:
        raise click.ClickException(f"`{' '.join(argv[:3])} …` failed (exit {r.returncode})")


def _bring_up_ap(ms: str) -> None:
    """Install + start the always-on network daemon, raise the AP, assert it's live.

    The net daemon owns AP + STA + captive :80 and boots in seconds independent
    of k3s readiness, so a phone always gets a captive sign-in page. Mirrors
    onboard step 7; the AP must be live before the final customer-flow
    validation hits ``https://10.42.0.1:443``.

    :4443 is the standalone sddc admin console when the sddc stack is present
    (the bootstrap gate makes that the norm): ``install-service-net`` writes the
    cutover env (net daemon releases :4443, serves loopback WAN ops on :4480)
    and ``_install_admin_console`` below installs + starts the console. No
    operator cutover steps remain.
    """
    _run([ms, "install-service-net", "--no-start"])
    started = subprocess.run(
        ["systemctl", "--user", "restart", "meeting-scribe-net.service"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if started.returncode != 0:
        click.secho(
            f"  net daemon start reported issues: {started.stderr.strip()[:160]}", fg="yellow"
        )
    _run([ms, "wifi", "up"])
    addrs = subprocess.run(
        ["ip", "-4", "addr", "show"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,  # noqa: S607
    )
    if _AP_IP in addrs.stdout:
        click.secho(f"  AP live - {_AP_IP} is up.", fg="green")
    else:
        click.secho(
            f"  WARNING: {_AP_IP} not visible yet; the validate step will confirm AP health.",
            fg="yellow",
        )
    _install_admin_console()


def _install_admin_console() -> None:
    """Install + start the standalone sddc admin console on :4443 (idempotent).

    Rewrites the console unit from the CURRENT sddc-cli venv and restarts it,
    so an upgraded box never keeps serving stale console code (the ":4443 is a
    really old version" failure: the unit survived upgrades and kept running
    the pre-upgrade venv). Skipped with a loud note when ``sddc`` is absent -
    the net daemon then keeps :4443 itself (install-service-net wrote no
    cutover env in that case, so the two states stay consistent).
    """
    sddc = shutil.which("sddc")
    if not sddc:
        click.secho(
            "  sddc console not on PATH - net daemon keeps :4443 (no standalone console).",
            fg="yellow",
        )
        return
    _run([sddc, "gb10", "admin", "install", "--quiet"])
    restarted = subprocess.run(
        ["systemctl", "--user", "restart", "sddc-gb10-admin.service"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if restarted.returncode != 0:
        click.secho(
            f"  console restart reported issues: {restarted.stderr.strip()[:160]}",
            fg="yellow",
        )
    else:
        click.secho("  admin console live on :4443 (standalone sddc console).", fg="green")


@cli.command()
@click.option(
    "--offline", is_flag=True, help="Build+load images locally instead of pulling from ghcr."
)
@click.option(
    "--enable-diarization", is_flag=True, help="Deploy pyannote diarization (requires HF_TOKEN)."
)
@click.option("--no-validate", is_flag=True, help="Skip the final customer-flow validation gate.")
@click.option(
    "--wait-timeout",
    default=DEFAULT_DEPLOY_WAIT_TIMEOUT,
    show_default=True,
    type=int,
    help="Helm --wait timeout (seconds).",
)
# @operator_command: the operator context is ENTERED at command start (re-exec
# via the operator's console when one is provisioned), not assumed from
# bootstrap ancestry. A direct non-operator invocation previously ran the whole
# flow, including _install_admin_console, in the caller's user manager and
# minted a duplicate :4443 console (2026-07-10).
@operator_command
def provision(
    offline: bool, enable_diarization: bool, no_validate: bool, wait_timeout: int
) -> None:
    """Stand a fresh GB10 up end-to-end from the public repos (runs as the operator).

    \b
    Steps:
      1. Host config (apt, WiFi regdomain, sysctl, udev, units, setcap, locale)
      2. Pre-reqs (headless user bus + /var/lib/meeting-scribe)
      3. k3s install (k3s + NVIDIA toolkit + helm + operator kubeconfig)
      4. (--offline) build+load images into containerd
      4c. pre-pull container images into containerd (online, before the bounded deploy wait)
      5. k3s deploy --stack all (meeting-scribe backends + autosre vLLM/proxies)
      6. autosre start (translate vLLM up + warm, FIRST) → meeting-scribe k3s enable
      7. AP / net-daemon bring-up (install-service-net + wifi up, assert 10.42.0.1)
      8. install-service --no-start → kiosk / remote-desktop / install-reconcile-service
         (boot pod-reconcile units) → start
      9. validate --customer-flow
    """
    ms = _console("meeting-scribe")
    if not ms:
        raise click.ClickException(
            "meeting-scribe console not found - is the venv built / on PATH?"
        )

    click.secho("\n=== meeting-scribe provision (fresh GB10 bring-up) ===", bold=True)

    # ── 0: HF-token gate (before ANY HF-dependent action / model pull) ───────
    # Fail fast here with the exact accept links rather than deep inside the
    # 80 GB model pull at deploy time.
    from meeting_scribe.cli.hf_probe import ensure_hf_token

    ensure_hf_token(enable_diarization=enable_diarization)

    # ── 1: host config ───────────────────────────────────────────────────────
    # configure_host also symlinks `meeting-scribe` AND `sddc` into /usr/local/bin
    # so the driver-baseline fix below (`sddc gb10 firmware apply`) is resolvable
    # by root, not just the operator.
    _step("1/9", "Host config (apt, WiFi, sysctl, udev, units, setcap, locale)")
    configure_host(operator_ctx.operator_user())

    # ── 1b: GPU driver baseline (before the 40 GB model pull + the deploy) ───
    # The FP8 vLLM stack CrashLoopBackOffs on a driver below the baseline, which
    # surfaces only as step 5's helm wait collapsing into an opaque timeout. Catch
    # it HERE, right after host-setup makes `sddc` root-resolvable, so the operator
    # never burns the model pull + a 900s timeout to discover a stale driver.
    from meeting_scribe.k3s._predeploy import assert_gpu_driver_baseline

    assert_gpu_driver_baseline()

    # ── 2: pre-reqs ──────────────────────────────────────────────────────────
    _step("2/9", "Pre-reqs: headless user bus + state dir")
    _ensure_headless_user_bus()
    _ensure_state_dir()

    # ── 3: k3s install ───────────────────────────────────────────────────────
    _step("3/9", "Install k3s + NVIDIA toolkit + helm + operator kubeconfig")
    _run([ms, "k3s", "install"])

    # ── 4: offline image load ────────────────────────────────────────────────
    if offline:
        _step("4/9", "Build + load images into k3s containerd (offline)")
        _run([ms, "k3s", "images-load", "--stack", "all"])
    else:
        click.secho("\n[4/9] online: helm pulls images from ghcr at deploy time.", fg="cyan")

    # ── 4b: pre-pull model weights (offline pods MUST find them) ─────────────
    # The vLLM/ASR/TTS pods run HF_HUB_OFFLINE, so on a cold /data/huggingface
    # they crash-loop with LocalEntryNotFoundError the moment they start: they
    # are not allowed to recover by downloading. Pre-pull the weights now, while
    # the box is still online, so the deploy lands on a warm cache. Idempotent:
    # an already-cached model is a fast no-op (the warm-cache case skips it).
    # --include-shared covers the autosre translation model (a customer box
    # always runs autosre locally); the gated diarization model is pulled only
    # when diarization is enabled (its EULA is only accepted then).
    _step("4b/9", "Pre-pull model weights to /data/huggingface (HF_HUB_OFFLINE pods)")
    pull_models = [ms, "gb10", "pull-models", "--include-shared"]
    if not enable_diarization:
        pull_models.append("--no-include-diarization")
    # A cold pull is ~40 GB (the 35B translation model dominates) and HF throttles
    # per-connection well below the raw link, so this legitimately runs far longer
    # than the default 1800s step timeout. Give it 2h of headroom; snapshot_download
    # resumes, so a re-run after any interruption continues where it left off.
    _run(pull_models, timeout=7200)

    # ── 4c: pre-pull container images (online) ───────────────────────────────
    # In online mode helm would otherwise pull the ~10 GB vLLM image (and the
    # 24-27 GB scribe ASR/TTS images) inline during step 5's bounded --wait, which
    # overruns on a throttled uplink. Pull them into containerd now, while still
    # online, so the wait covers only model load from local disk. Idempotent: an
    # already-local image is a fast no-op. The outer timeout sits above the strict
    # pull budget so the runner never cuts a slow pull off early.
    _step("4c/9", "Pre-pull container images to containerd (online)")
    prepull = [ms, "k3s", "images-pull", "--stack", "all"]
    if enable_diarization:
        prepull.append("--enable-diarization")
    _run(prepull, timeout=PREPULL_BUDGET_S + 300)

    # ── 5: deploy both stacks ────────────────────────────────────────────────
    _step("5/9", "Deploy both stacks (helm install meeting-scribe + autosre)")
    ms_deploy = [
        ms,
        "k3s",
        "deploy",
        "--stack",
        "meeting-scribe",
        "--wait-timeout",
        str(wait_timeout),
    ]
    if enable_diarization:
        ms_deploy.append("--enable-diarization")
    _run([ms, "k3s", "deploy", "--stack", "autosre", "--wait-timeout", str(wait_timeout)])
    _run(ms_deploy)

    # ── 6: cutovers (autosre FIRST so translate is up before the ms gate) ────
    # autosre's old `k3s enable` cutover died with the k3s-only refactor
    # (endpoints are chart-pinned ClusterIPs; no URL mirroring left to do).
    # `autosre start` is its k3s-native successor: scale vLLM to 1, wait for
    # the rollout, warm with one real inference, so the health-gated
    # `meeting-scribe k3s enable` below sees a live translate backend.
    _step("6/9", "Cluster cutovers (autosre start → meeting-scribe k3s enable)")
    autosre = _console("autosre")
    if autosre:
        _run([autosre, "start"])
    else:
        click.secho("  autosre console not found - skipping translate bring-up.", fg="yellow")
    _run([ms, "k3s", "enable"])

    # ── 7: AP / net-daemon bring-up ──────────────────────────────────────────
    _step("7/9", "AP / net-daemon bring-up (install-service-net + wifi up)")
    _bring_up_ap(ms)

    # ── 8: host service ──────────────────────────────────────────────────────
    _step("8/9", "Install + start the host meeting-scribe service")
    _run([ms, "install-service", "--no-start"])
    # HDMI kiosk units (cage + chromium + the hot-plug reactor). Idempotent
    # and display-independent: it only drops the systemd units + udev rule.
    # Dormant by default: gdm is left running so the HDMI port shows the
    # normal desktop login, and the kiosk stays off until an operator opts
    # in via Settings (hdmi_enabled) or `meeting-scribe kiosk enable`. Without
    # this install the opt-in would have nothing to enable. --no-start because
    # no monitor is assumed attached during provisioning.
    _run([ms, "kiosk", "install", "--no-start"])
    # Browser remote desktop of the real seat0 console (admin-gated /desktop):
    # root auth-helper + unprivileged stream units + the headless 1080p xorg
    # config. --no-start enables the units without starting them now, so they
    # come up on the next graphical.target and a reboot applies the 1080p config
    # too (the resolution force is skipped when a real monitor is attached).
    _run([ms, "remote-desktop", "physical", "install", "--no-start"])
    # Reboot auto-heal: install the boot pod-reconcile units so a host reboot
    # self-heals the k3s GPU backends (kubelet loses a pod's sandbox in the reboot
    # window, leaving a backend 0/1 Unknown, or vLLM crash-loops on a cold GPU)
    # with no operator action. Units only (Type=exec, they fire on the next boot
    # and never gate the boot chain). Idempotent.
    _run([ms, "k3s", "install-reconcile-service"])
    _run([ms, "start"])

    # ── 9: validate ──────────────────────────────────────────────────────────
    if no_validate:
        click.secho("\n[9/9] --no-validate: skipping customer-flow validation.", fg="yellow")
    else:
        _step("9/9", "Validate (meeting-scribe validate --customer-flow)")
        _run([ms, "validate", "--customer-flow"])

    click.secho(
        "\n✓ provision complete - the appliance is live and OFFLINE in steady state.",
        fg="green",
        bold=True,
    )
    click.echo("  Admin UI: https://10.42.0.1:443   |   Upgrade later: `meeting-scribe upgrade`")
