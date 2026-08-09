#!/usr/bin/env python3
"""Local CI parity runner - mirror the GitHub Actions checks pre-push.

CI is the fail-safe, not the first line of detection. Every step here lines up
with a step in ``.github/workflows/tests.yml`` so a green local run predicts a
green PR. If you add a CI step, add it here too.

Default ("light") scope - the lanes that block PR merges and finish in
under two minutes:
  * lint (ruff check/format, secret scan, UI/how-it-works validators)
  * smoke (marker-orphan check, pytest unit, node --test JS)
  * security (pip-audit, npm audit overlay)

Heavy lanes - opt in via ``--full`` or ``CI_LOCAL_FULL=1`` env:
  * browser-smoke (Playwright Chromium suite, ~50 s + chromium download)
  * quality (saved-meeting live ASR/translation/TTS regression, ~50 s, needs
    the live stack warm)

The pre-push hook runs in light mode by default so committing/pushing isn't
gated on browser tests every time. Run ``--full`` (or ``CI_LOCAL_FULL=1
git push``) before a release / after a frontend or audio-pipeline refactor
to validate the heavy lanes too.

CodeQL has no practical local equivalent - run it via ``gh`` after push if you
need it.

Usage:
  python3 scripts/ci_local.py             # light pipeline (default)
  python3 scripts/ci_local.py --full      # everything, incl. browser + saved-meeting
  python3 scripts/ci_local.py --only lint # single lane (any of the lanes above)
  CI_LOCAL_FULL=1 git push                # push with the full pipeline
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# Sibling-module import: this script is invoked as ``python3
# scripts/ci_local.py``, so ``sys.path[0]`` is ``scripts/``. Single
# source of truth for the unit-suite marker expression - also
# imported by ``scripts/run_coverage_gate.py``.
from _test_markers import unit_test_marker_expr

ROOT = Path(__file__).resolve().parent.parent


def _venv_python() -> str:
    """Resolve the repo's venv interpreter when present.

    ``python3 scripts/ci_local.py`` is often run via mise's base
    interpreter (the venv is not auto-activated for ad-hoc command
    invocations). That base interpreter doesn't have the project's
    runtime deps (pip_audit, the meeting_scribe package itself, etc.),
    so steps that invoke ``sys.executable -m <pkg>`` would otherwise
    fail with ``ModuleNotFoundError``. Detect the repo venv and use
    its python where it exists; fall back to ``sys.executable``.
    """
    candidate = ROOT / ".venv" / "bin" / "python"
    if candidate.exists():
        return str(candidate)
    return sys.executable


def _venv_tool(name: str) -> str:
    """Resolve a venv console tool (ruff, etc.) so the gate runs the pinned
    version deterministically.

    Steps that call a bare tool name pick up whatever that name resolves to on
    PATH, which differs depending on whether mise has activated the venv. That
    skew let an unformatted file pass pre-push under an older PATH ``ruff`` while
    the pinned venv ``ruff`` would have flagged it. Prefer the venv's copy; fall
    back to the bare name when the venv is absent (a fresh disposable worktree).
    """
    candidate = ROOT / ".venv" / "bin" / name
    if candidate.exists():
        return str(candidate)
    return name


# pip-audit suppressions. Mirror of the --ignore-vuln list in
# .github/workflows/tests.yml. AUDITED 2026-06-22 against an unfiltered
# `pip-audit --strict --vulnerability-service osv`: every entry below still
# matches a LIVE finding. This pass deleted ~16 stale entries that no longer
# fired (pip CVE-2026-3219/-6357/PYSEC-2026-196, paramiko CVE-2026-44405,
# urllib3 CVE-2026-44432/-44431, and 10 superseded torch CVEs). Rule when adding
# one: prefer a dep bump; only ignore what has no fix or is provably not shipped,
# and on every dep bump re-run the UNFILTERED scan and delete any ID here that no
# longer matches a live finding, so suppressions cannot silently rot.
#
# - CVE-2025-3000 (alias GHSA-rrmf-rvhw-rf47): torch 2.11.0 memory-corruption,
#   LOCAL-access only, NO upstream fix. torch IS shipped (core dep). Drop when
#   torch ships a fixed release.
# - GHSA-6v7p-g79w-8964: msgpack 1.1.2, pulled ONLY by pip-audit's own chain
#   (pip-audit -> cachecontrol -> msgpack), never shipped. Fix exists (1.2.1);
#   drop once the audit tooling resolves cachecontrol against msgpack>=1.2.1.
# - CVE-2026-0994 (protobuf json_format.ParseDict DoS), CVE-2026-1839 +
#   PYSEC-2025-217 (transformers X-CLIP checkpoint-conversion RCE, no fix),
#   CVE-2026-4372 + PYSEC-2026-2290 (transformers 4.57.6, fixed only in 5.3.0 /
#   5.5.0): all pulled ONLY by the `bench` extra (unbabel-comet ->
#   transformers/protobuf) for offline translation scoring, never shipped (the
#   appliance is transformers-free, pyproject "stays transformers-free").
#   transformers 5.x fixes are blocked by unbabel-comet's <5 pin.
# - PYSEC-2026-3447: setuptools 81.0.0 build-time tooling only; not pinned in the
#   runtime requirements.lock and never imported by the shipped appliance. Fix
#   83.0.0 lands whenever the venv's build backend refreshes.
# - PYSEC-2026-196 / -1796 / -2875 / -2876: pip 25.3, all fixed only in pip 26.x,
#   which the dev extras deliberately hold back (pip-tools 7.6.0 crashes under
#   pip >= 26; see the "pip<26" entry in pyproject.toml). pip is install-time
#   tooling, never a shipped runtime import. Drop all four together with that
#   hold the first pip-tools release that supports pip 26.
# pillow was BUMPED 12.2.0 -> 12.3.0 (fixes PYSEC-2026-3451/-3452/-3453 et al),
# not suppressed: it is shipped (python-pptx) and the fix is a patch, so the rule
# above ("prefer a dep bump") applies.
PIP_AUDIT_IGNORES = (
    "CVE-2025-3000",
    "GHSA-6v7p-g79w-8964",
    "CVE-2026-0994",
    "CVE-2026-1839",
    "PYSEC-2025-217",
    "CVE-2026-4372",
    "PYSEC-2026-2290",
    "PYSEC-2026-3447",
    "PYSEC-2026-196",
    "PYSEC-2026-1796",
    "PYSEC-2026-2875",
    "PYSEC-2026-2876",
)
LIVE_STACK_MEETING_FILE = ROOT / ".local" / "live_stack_meetings.txt"
_ENV_FILE = ROOT / ".env"


def _read_backend_urls() -> dict[str, str]:
    """Backend URLs as the app resolves them: chart-pinned ClusterIP constants,
    with a ``.env`` line as an explicit manual override.

    Passed through to the regression script so it probes the same backends the
    live app dials.
    """
    # The pre-commit hook runs this script outside the venv: put src/ on the
    # path so the constants module resolves either way.
    src = str(ROOT / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from meeting_scribe import cluster_ips

    defaults = {
        "SCRIBE_ASR_VLLM_URL": cluster_ips.K3S_ASR_URL,
        "SCRIBE_TTS_VLLM_URL": cluster_ips.K3S_TTS_URL,
        "SCRIBE_TRANSLATE_VLLM_URL": cluster_ips.K3S_TRANSLATE_URL,
    }
    if not _ENV_FILE.exists():
        return defaults
    pairs = {
        k.strip(): v.strip()
        for line in _ENV_FILE.read_text().splitlines()
        if "=" in line and not line.strip().startswith("#")
        for k, _, v in [line.partition("=")]
    }
    return {key: pairs.get(key, default) for key, default in defaults.items()}


class Step:
    __slots__ = ("argv", "cwd", "env_extra", "lane", "name")

    def __init__(
        self,
        lane: str,
        name: str,
        argv: list[str],
        cwd: Path | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> None:
        self.lane = lane
        self.name = name
        self.argv = argv
        self.cwd = cwd or ROOT
        self.env_extra = env_extra or {}


def lint_steps() -> list[Step]:
    return [
        Step("lint", "ruff check", [_venv_tool("ruff"), "check", "src/", "tests/"]),
        Step(
            "lint",
            "ruff format --check",
            [_venv_tool("ruff"), "format", "--check", "src/", "tests/"],
        ),
        Step("lint", "secret scan", [sys.executable, "scripts/check_secrets.py"]),
        # XSS-shape lint over static/js/ - catches the regression class
        # the 2026-05-22 status-poll fix closed (server-derived strings
        # interpolated into innerHTML without esc()).
        Step(
            "lint",
            "innerhtml-xss lint",
            [sys.executable, "scripts/check_innerhtml_xss.py"],
        ),
        # Whole-repo validators that used to live in ``.githooks/pre-commit``.
        # Moved here when we split the hooks into fast pre-commit + heavy
        # pre-push so a one-file commit doesn't get blocked on unrelated
        # pre-existing tech debt.
        Step("lint", "ui-style validator", [sys.executable, "scripts/check_ui_style.py"]),
        # Security-suppression guard: no broad file-level `S` ignore on shipped
        # code (src/, containers/), so a future subprocess/TLS/bind finding there
        # can never be silently swallowed by a per-file ignore.
        Step(
            "lint",
            "security-ignores guard",
            [sys.executable, "scripts/check_security_ignores.py"],
        ),
        # Privacy-Mode guard: every meeting-tree path must go through the
        # ephemeral resolver so it can be redirected to scratch + wiped.
        Step(
            "lint",
            "ephemeral-resolver guard",
            [sys.executable, "scripts/check_ephemeral_resolver.py"],
        ),
        Step(
            "lint",
            "how-it-works validator",
            [sys.executable, "scripts/validate_how_it_works.py"],
        ),
        # Cross-source claim validator for the hardware-scaling
        # editorial page. Self-contained (stdlib-only), reads its own
        # claims JSON manifest, and cross-checks the rendered prose
        # against repo source files.
        Step(
            "lint",
            "hardware-scaling validator",
            [sys.executable, "scripts/validate_hardware_scaling.py"],
        ),
        # index.html is authored as fragments under static/index/ and built
        # into static/dist/index.html. This gate trips iff the committed built
        # file diverges from a fresh concat of the fragments (the app.css ?v=
        # stamp is masked - build_css owns it, checked below). Read-only.
        Step(
            "lint",
            "index.html build freshness check",
            [sys.executable, "scripts/build_html.py", "--mode", "check"],
        ),
        # Tailwind v4 build freshness gate. Trips iff the committed CSS in
        # static/css/dist/ (or any HTML cache-bust ?v= stamp) diverges from
        # what a fresh build would produce. `--mode check` writes to a temp
        # dir and byte-compares - never mutates the worktree. Cheap (<1s
        # for the current entry count), so it earns its place in lint.
        Step(
            "lint",
            "css build freshness check",
            [sys.executable, "scripts/build_css.py", "--mode", "check"],
        ),
        # House line-count ceiling: fail if any hand-authored code file exceeds
        # the limit. Fast + deterministic (no AI). Vendored from the upstream
        # generator; the dist/ build artifacts are excluded. No grandfathering.
        Step(
            "lint",
            "file-size ceiling (<=1000 lines)",
            [sys.executable, "tools/check_file_ceiling.py", "."],
        ),
    ]


def _xdist_enabled() -> bool:
    """Phase-A opt-in for pytest-xdist. Default is serial (off).

    Operators who want to try ``-n auto`` set ``CI_LOCAL_PYTEST_XDIST=1``.
    Flipping the DEFAULT to on is a separate, later change - gated on a
    clean 10x ``-n auto`` compatibility audit. Until then
    the parallel-safe slice only fans out across workers when this env
    var is explicitly set.
    """
    return os.environ.get("CI_LOCAL_PYTEST_XDIST") == "1"


def _pytest_unit_argv(*, serial_only: bool) -> list[str]:
    """Build the pytest argv for one slice of the unit suite.

    Used by the pre-push smoke lane's two passes. The marker
    expression comes from ``_test_markers.unit_test_marker_expr`` -
    single source of truth shared with ``run_coverage_gate.py``. No
    ``--cov`` here: that's the CI gate's job, and the instrumentation
    overhead is a measurable chunk of the pre-push wall time.

    When ``CI_LOCAL_PYTEST_XDIST=1`` is set, the PARALLEL-SAFE slice
    (``serial_only=False``) fans out across workers via ``-n auto``.
    The serial-only slice NEVER gets ``-n auto`` - those tests
    (fork-multiprocessing, AsyncMock-via-to_thread) are exactly the
    ones that must stay on a single worker.
    """
    argv = [
        _venv_python(),
        "-m",
        "pytest",
        "-o",
        "addopts=",  # neutralise pyproject default so our -m is unambiguous
        "-m",
        unit_test_marker_expr(serial_only=serial_only),
        "tests/",
    ]
    if not serial_only and _xdist_enabled():
        argv += ["-n", "auto"]
    return argv


def _gate_data_root() -> str:
    """A throwaway, writable DATA root for the preflight gate step.

    The demo-preflight step exercises the preflight pipeline wiring, not the
    durability of the live appliance data tree. Run from a private dev checkout
    (as the operator, not the appliance service user), ``resolve_data_root()``
    would otherwise resolve to the box's ``/data/meeting-scribe`` (owned by the
    public-clone service user) and the ``data_root_durable`` check would fail on
    a write-permission cross-check that has nothing to do with the code under
    test. Pinning ``SCRIBE_DATA_ROOT`` to a fresh temp dir (env override, the
    highest-priority resolver input) keeps the gate hermetic, the same way the
    pytest conftest pins it for the in-process suite.
    """
    root = Path(tempfile.mkdtemp(prefix="ms-ci-data-root-"))
    (root / "meetings").mkdir(exist_ok=True)
    (root / "diagnostics").mkdir(exist_ok=True)
    return str(root)


def _preflight_runner() -> list[str]:
    """Argv prefix that runs THIS checkout's ``meeting-scribe`` preflight.

    Prefer the repo venv's editable console script (so dev source is what runs,
    not a system-wide public-clone symlink); fall back to the venv python's
    ``-m meeting_scribe`` (still the editable package), and finally the base
    interpreter ``-m meeting_scribe`` for a fresh worktree with no venv (which
    the step pairs with ``PYTHONPATH=src``).
    """
    console = ROOT / ".venv" / "bin" / "meeting-scribe"
    if console.exists():
        return [str(console)]
    return [_venv_python(), "-m", "meeting_scribe"]


def smoke_steps() -> list[Step]:
    gate_data_root = _gate_data_root()
    return [
        Step(
            "smoke",
            "marker-orphan check",
            [sys.executable, "scripts/hooks/check_marker_orphans.py"],
        ),
        Step(
            "smoke",
            "scrubbed-fixture check",
            [sys.executable, "scripts/hooks/check_scrubbed_fixtures.py"],
        ),
        # Pre-push fast path: TWO pytest passes, no coverage. The CI
        # workflow still calls ``scripts/run_coverage_gate.py`` which
        # adds ``--cov`` + the floor gate (different shape, same
        # marker expressions via the shared helper). Splitting the
        # slice into parallel-safe + serial-only here is what unlocks
        # the future xdist opt-in (Commit 5 in the plan): the
        # parallel-safe pass can pick up ``-n auto`` without
        # serializing the fork-multiprocessing or AsyncMock-via-
        # to_thread tests against each other.
        Step(
            "smoke",
            "pytest unit suite (parallel-safe slice)",
            _pytest_unit_argv(serial_only=False),
            env_extra={"PYTHONPATH": "src"},
        ),
        Step(
            "smoke",
            "pytest unit suite (serial-only slice)",
            _pytest_unit_argv(serial_only=True),
            env_extra={"PYTHONPATH": "src"},
        ),
        Step(
            "smoke",
            "node --test JS suite",
            ["node", "--test"] + sorted(str(p) for p in (ROOT / "tests/js").glob("*.test.mjs")),
        ),
        Step(
            "smoke",
            # Phase 6 - run the demo gate with hardware checks skipped
            # (CI doesn't have the SP325 / nmcli stack). This exercises
            # the entire preflight pipeline + the wiring of the demo
            # checks; the hardware-bound branches no-op via
            # ``--skip-hardware``. The corresponding GB10 invocation is
            # ``meeting-scribe demo-smoke`` (which runs without
            # ``--skip-hardware``).
            "preflight --mode=demo --skip-hardware --skip-backends",
            # Run THIS checkout's preflight, not whatever ``meeting-scribe``
            # happens to be first on PATH. On a provisioned box a system-wide
            # ``/usr/local/bin/meeting-scribe`` symlinks into the PUBLIC clone
            # (``/data/repos/meetingscribe``), so a bare ``meeting-scribe`` here
            # would test public-main code against the appliance ``/data`` from a
            # private dev push. Prefer the repo venv's editable console script;
            # fall back to ``<venv python> -m meeting_scribe`` (then the mise base
            # interpreter, which can import the package via PYTHONPATH=src).
            _preflight_runner()
            + [
                "preflight",
                "--mode=demo",
                "--skip-hardware",
                # The pre-push gate exercises the preflight pipeline + wiring,
                # not live backend health: a code push from a box not currently
                # serving meetings (coding/imagegen on the shared GPU) must not
                # depend on running inference pods. demo-smoke on the box still
                # runs the full check WITH backends.
                "--skip-backends",
                "--wait",
                "30",
            ],
            # Hermetic DATA root: the gate tests the preflight pipeline, not the
            # live appliance /data tree (which a dev-checkout operator cannot
            # write). See _gate_data_root. PYTHONPATH=src covers the no-venv
            # fallback in _preflight_runner.
            env_extra={"SCRIBE_DATA_ROOT": gate_data_root, "PYTHONPATH": "src"},
        ),
    ]


def quality_steps() -> list[Step]:
    meeting_ids = os.environ.get("LIVE_STACK_MEETING_IDS")
    if meeting_ids:
        ids = meeting_ids.split()
    elif LIVE_STACK_MEETING_FILE.exists():
        ids = [
            line.strip()
            for line in LIVE_STACK_MEETING_FILE.read_text().splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
    else:
        ids = []
    if not ids:
        return [
            Step(
                "quality",
                "saved-meeting live ASR/translation/TTS regression",
                [
                    sys.executable,
                    "-c",
                    (
                        "print('SKIP: set LIVE_STACK_MEETING_IDS or create "
                        ".local/live_stack_meetings.txt to run the private "
                        "saved-meeting live-stack regression')"
                    ),
                ],
            )
        ]
    out = os.environ.get(
        "LIVE_STACK_REGRESSION_OUT",
        str(Path(tempfile.gettempdir()) / "meeting_scribe_live_stack_regression_hook.json"),
    )
    urls = _read_backend_urls()
    return [
        Step(
            "quality",
            "saved-meeting live ASR/translation/TTS regression",
            [
                sys.executable,
                "scripts/bench/live_stack_regression.py",
                "--meeting-ids",
                *ids,
                "--asr-url",
                urls["SCRIBE_ASR_VLLM_URL"],
                "--translate-url",
                urls["SCRIBE_TRANSLATE_VLLM_URL"],
                "--tts-url",
                urls["SCRIBE_TTS_VLLM_URL"],
                "--out",
                out,
            ],
            env_extra={"PYTHONPATH": "src"},
        )
    ]


def judge_steps() -> list[Step]:
    """Translation-quality judge gate.

    Light-weight CI lane that:
      * sweeps eval-out/ for entries older than 30 days
        (privacy commitment from docs/eval-privacy.md)
      * runs the harness's unit tests
      * sanity-checks the frozen ee0498cc baseline fixture parses + has
        the required keys

    Does NOT run a real score pass - that needs autosre :8010 + ~5 min
    wallclock; operators run it explicitly via
    ``python scripts/eval/judge_translation.py score …``.
    """
    baseline_fixture = (
        ROOT
        / "tests"
        / "fixtures"
        / "eval"
        / ("ee0498cc-2876-41a2-bd84-ef74d80dba80.baseline.json")
    )
    return [
        Step(
            "judge",
            "eval-out 30-day retention sweep",
            [sys.executable, "scripts/eval/sweep_eval_out.py", "--max-age-days", "30"],
        ),
        Step(
            "judge",
            "judge harness unit tests",
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "tests/test_judge_translation.py",
            ],
        ),
        Step(
            "judge",
            "baseline fixture parses + has rubric_means.overall",
            [
                sys.executable,
                "-c",
                (
                    "import json,sys,pathlib;"
                    f"p=pathlib.Path({str(baseline_fixture)!r});"
                    "d=json.loads(p.read_text());"
                    "assert d['meeting_id']=='ee0498cc-2876-41a2-bd84-ef74d80dba80';"
                    "assert isinstance(d['rubric_means']['overall'],(int,float));"
                    "assert len(d['bottom_decile_segments'])>=1"
                ),
            ],
        ),
    ]


def security_steps() -> list[Step]:
    overlay = ROOT / "overlay"
    # Cached wrapper around the real ``pip-audit``. Same ``--strict
    # --vulnerability-service osv`` audit; cache keyed on the
    # ``pip freeze`` fingerprint of the audited venv (NOT just
    # ``requirements.lock`` - the venv also has ``[dev]`` extras).
    # See ``scripts/pip_audit_cached.py`` for the cache contract.
    # CI's ``tests.yml`` continues to call real ``pip-audit`` directly,
    # so the OSV catalog is consulted ≥ once per PR merge.
    pip_argv = [
        _venv_python(),
        str(ROOT / "scripts" / "pip_audit_cached.py"),
    ]
    for cve in PIP_AUDIT_IGNORES:
        pip_argv.append(f"--ignore-vuln={cve}")
    steps = [Step("security", "pip-audit", pip_argv)]
    # The Electron overlay tree was removed in favour of in-browser PiP float
    # delivery, so only audit it when it is actually present. Without this
    # guard the step fails on the missing directory after the removal.
    if overlay.is_dir():
        steps.append(
            Step(
                "security",
                "npm audit overlay",
                # Mirror the CI workflow: generate package-lock.json on the fly
                # if it's missing, then audit. The overlay tree commits no
                # lockfile because Electron is the only direct dep and we don't
                # want a 60k-line file in review.
                [
                    "bash",
                    "-lc",
                    "if [ -f package-lock.json ]; then "
                    "  npm audit --audit-level=moderate --omit=dev; "
                    "else "
                    "  npm install --package-lock-only && "
                    "  npm audit --audit-level=moderate --omit=dev; "
                    "fi",
                ],
                cwd=overlay,
            )
        )
    return steps


def browser_steps() -> list[Step]:
    return [
        Step(
            "browser-smoke",
            "playwright browser smoke",
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/browser/",
                "-v",
                "--tb=short",
                "-m",
                "browser",
            ],
            env_extra={"PYTHONPATH": "src"},
        ),
    ]


def bootstrap_smoke_steps() -> list[Step]:
    """Isolated bwrap smoke-test of the bootstrap.sh staging path.

    Drives the REAL bootstrap staging steps across the leftover-state matrix
    (cold install, idempotent reuse, dangling/mismatched venv) in a rootless
    sandbox. Opt-in (heavy): needs ``bwrap`` and a one-time network warmup. The
    harness self-warms, so this is a single self-contained step.
    """
    return [
        Step(
            "bootstrap-smoke",
            "bootstrap staging smoke (bwrap state matrix)",
            [sys.executable, "scripts/bootstrap_smoke.py"],
        ),
    ]


def run_step(step: Step) -> tuple[bool, float]:
    """Run a step, STREAMING its output live. Used for the serial path
    (``--only``, heavy lanes) where interleaving isn't a concern."""
    label = f"[{step.lane}] {step.name}"
    print(f"\n── {label} ─────────────────────────────────────────────")
    env = os.environ.copy()
    env.update(step.env_extra)
    started = time.monotonic()
    try:
        proc = subprocess.run(step.argv, cwd=step.cwd, env=env, check=False)
        ok = proc.returncode == 0
    except FileNotFoundError as exc:
        print(f"missing binary: {exc}", file=sys.stderr)
        ok = False
    elapsed = time.monotonic() - started
    status = "PASS" if ok else "FAIL"
    print(f"── {label}: {status} in {elapsed:.1f}s")
    return ok, elapsed


def run_step_captured(step: Step) -> tuple[bool, float, str]:
    """Run a step, CAPTURING stdout+stderr into a string buffer.

    Used by the concurrent-lane path so output from lanes running in
    parallel doesn't interleave on the terminal. The caller flushes
    the buffer in a deterministic lane order after all lanes finish.
    """
    label = f"[{step.lane}] {step.name}"
    env = os.environ.copy()
    env.update(step.env_extra)
    started = time.monotonic()
    body = ""
    try:
        proc = subprocess.run(
            step.argv, cwd=step.cwd, env=env, check=False, capture_output=True, text=True
        )
        ok = proc.returncode == 0
        body = proc.stdout + proc.stderr
    except FileNotFoundError as exc:
        body = f"missing binary: {exc}\n"
        ok = False
    elapsed = time.monotonic() - started
    status = "PASS" if ok else "FAIL"
    rendered = (
        f"\n── {label} ─────────────────────────────────────────────\n"
        f"{body}"
        f"── {label}: {status} in {elapsed:.1f}s\n"
    )
    return ok, elapsed, rendered


def _run_lane_captured(steps: list[Step]) -> list[tuple[Step, bool, float, str]]:
    """Run a single lane's steps serially (capturing each). Returns one
    tuple per step. Preserves intra-lane ordering (e.g. ``ruff check``
    before ``ruff format --check``)."""
    results: list[tuple[Step, bool, float, str]] = []
    for step in steps:
        ok, elapsed, rendered = run_step_captured(step)
        results.append((step, ok, elapsed, rendered))
    return results


# Lanes safe to run concurrently on a developer box. The heavy lanes
# (browser-smoke, quality, judge) are excluded - they contend on GPU /
# the live backend stack / chromium and are easier to triage serially.
_LIGHT_LANES = ("lint", "smoke", "security")
# Canonical print order for captured output, so a parallel run reads
# top-to-bottom the same way every time regardless of which lane
# finished first.
_LANE_PRINT_ORDER = ("lint", "smoke", "security", "judge", "quality", "browser-smoke")


def precheck(lanes: set[str]) -> None:
    """Bail before running anything if a binary needed by ``lanes`` is missing."""
    needs: dict[str, str] = {}
    if "lint" in lanes:
        needs["ruff"] = "ruff"
    if "smoke" in lanes:
        needs["node"] = "node"
    if "security" in lanes:
        needs["npm"] = "npm"
    if "browser-smoke" in lanes:
        needs["playwright"] = "playwright (pip install -e '.[dev]' && playwright install chromium)"

    missing = [pkg for binary, pkg in needs.items() if shutil.which(binary) is None]
    if "security" in lanes:
        try:
            import pip_audit  # noqa: F401
        except ImportError:
            missing.append("pip-audit (pip install pip-audit)")
    if missing:
        print(
            "ci-local needs these on PATH first:\n  "
            + "\n  ".join(missing)
            + "\nInstall via: pip install -e '.[dev]' pip-audit  &&  apt install nodejs npm",
            file=sys.stderr,
        )
        sys.exit(127)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--only",
        choices=("lint", "smoke", "quality", "security", "browser", "judge", "bootstrap-smoke"),
        help="Run a single lane.",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help=(
            "Include the heavy lanes (browser-smoke + saved-meeting quality "
            "regression). Equivalent to ``CI_LOCAL_FULL=1``. Default is the "
            "light pipeline (lint + smoke + security)."
        ),
    )
    args = parser.parse_args()

    full = args.full or os.environ.get("CI_LOCAL_FULL", "").strip() not in (
        "",
        "0",
        "false",
        "False",
    )

    if args.only == "lint":
        steps = lint_steps()
    elif args.only == "smoke":
        steps = smoke_steps()
    elif args.only == "quality":
        steps = quality_steps()
    elif args.only == "security":
        steps = security_steps()
    elif args.only == "browser":
        steps = browser_steps()
    elif args.only == "judge":
        steps = judge_steps()
    elif args.only == "bootstrap-smoke":
        steps = bootstrap_smoke_steps()
    else:
        steps = lint_steps() + smoke_steps()
        if full:
            steps += browser_steps() + quality_steps() + judge_steps() + bootstrap_smoke_steps()
        steps += security_steps()

    mode = "full" if full else "light"
    print(f"ci-local: mode={mode} (set CI_LOCAL_FULL=1 or pass --full for heavy lanes)")
    precheck({step.lane for step in steps})

    failures: list[tuple[Step, float]] = []
    total_started = time.monotonic()

    # Split into the light lanes (safe to run concurrently) and the
    # heavy lanes (run serially after). ``--only`` produces a single
    # lane, which falls through the concurrent path with one worker -
    # functionally identical to serial but via the same code.
    light_steps = [s for s in steps if s.lane in _LIGHT_LANES]
    heavy_steps = [s for s in steps if s.lane not in _LIGHT_LANES]

    if light_steps:
        # Group by lane; each lane runs its own steps serially in a
        # worker thread, lanes run concurrently. Subprocesses are
        # GIL-irrelevant so threads give real parallelism here.
        light_by_lane: dict[str, list[Step]] = {}
        for step in light_steps:
            light_by_lane.setdefault(step.lane, []).append(step)

        lane_order = [lane for lane in _LANE_PRINT_ORDER if lane in light_by_lane]
        print(
            f"\n▶ running {len(lane_order)} lane(s) concurrently: "
            f"{', '.join(lane_order)} (output grouped by lane below)",
            flush=True,
        )
        with ThreadPoolExecutor(max_workers=3) as ex:
            future_to_lane = {
                ex.submit(_run_lane_captured, lane_steps): lane
                for lane, lane_steps in light_by_lane.items()
            }
            lane_results: dict[str, list[tuple[Step, bool, float, str]]] = {}
            # as_completed gives a live tick as each lane finishes - the
            # long pytest lane no longer runs fully silent. Full output
            # still flushes in canonical order after the pool drains.
            for fut in as_completed(future_to_lane):
                lane = future_to_lane[fut]
                results = fut.result()
                lane_results[lane] = results
                lane_ok = all(ok for _step, ok, _elapsed, _rendered in results)
                print(f"  {'✓' if lane_ok else '✗'} lane {lane} done", flush=True)

        # Flush captured output in canonical lane order - deterministic
        # top-to-bottom read regardless of which lane finished first.
        for lane in _LANE_PRINT_ORDER:
            for step, ok, elapsed, rendered in lane_results.get(lane, []):
                print(rendered, end="")
                if not ok:
                    failures.append((step, elapsed))

    # Heavy lanes (browser-smoke / quality / judge) - serial, streaming.
    for step in heavy_steps:
        ok, elapsed = run_step(step)
        if not ok:
            failures.append((step, elapsed))

    total = time.monotonic() - total_started
    print("\n══════════════════════════════════════════════════════════════")
    if failures:
        print(f"FAIL ({mode}): {len(failures)} step(s) failed in {total:.1f}s total")
        for step, elapsed in failures:
            print(f"  - [{step.lane}] {step.name} ({elapsed:.1f}s)")
        return 1
    print(f"OK ({mode}): {len(steps)} step(s) green in {total:.1f}s total")
    return 0


if __name__ == "__main__":
    sys.exit(main())
