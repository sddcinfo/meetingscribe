#!/usr/bin/env python3
"""Isolated, deterministic smoke-test of the bootstrap.sh staging path.

The customer install (`bootstrap.sh`) has broken twice on the staging path
(resolve a Python via mise, build the staging venv), each time from a different
leftover-state on the box. Nothing tested that path before publish. This harness
runs the REAL `bootstrap.sh` staging steps inside a rootless `bwrap` sandbox,
across the leftover-state matrix that has bitten us, and asserts each ends with a
healthy venv on the exact pinned interpreter, built precompiled (never from
source). It is fast and offline after a one-time warmup, so it can be a hard
publish gate (see `sddc release` `_run_bootstrap_smoke_gate`).

Why a sandbox, not a host run: the host `python3` is already a >=3.14 mise
interpreter, so a naive host run takes bootstrap's "system python is new enough"
branch and never exercises the mise-install path that broke. The sandbox scrubs
mise from PATH (system python is 3.12), gives a throwaway `/opt/...` + a clean
HOME (so mise ignores the global tool config), and binds read-only warm caches so
the matrix runs with no network (`--unshare-net` in `--prove-offline`).

Usage:
    bootstrap_smoke.py --warmup            # one-time: seed the warm cache (online)
    bootstrap_smoke.py                     # run the fast state matrix (S1, S3-S5)
    bootstrap_smoke.py --only S4           # one scenario
    bootstrap_smoke.py --prove-offline     # run the matrix under --unshare-net
    bootstrap_smoke.py --full-deps         # S1 with the real lockfile + `--help`
    bootstrap_smoke.py --online-probe      # separately check the pin is still
                                           # published precompiled (not a gate)
    bootstrap_smoke.py --keep              # keep scenario workdirs for inspection

Exit 0 iff every selected scenario passed.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MISE_TOML = REPO_ROOT / "mise.toml"
# bootstrap.sh hard-codes this staging dir; we shadow it with a per-scenario bind
# so the real one (and the live box) is never touched.
STAGE_MOUNT = "/opt/meeting-scribe-bootstrap"
WARM_ROOT = Path(
    os.environ.get(
        "SDDC_BOOTSTRAP_SMOKE_CACHE", str(Path.home() / ".cache" / "sddc" / "bootstrap-smoke")
    )
)
WARM_MISE_DATA = WARM_ROOT / "mise-data"  # a fully-installed template MISE_DATA_DIR
WARM_MISE_CACHE = WARM_ROOT / "mise-cache"  # mise download cache (the python tarball)
WARM_WHEELHOUSE = WARM_ROOT / "wheelhouse"  # pip + build-backend wheels, for offline -e .
RUNS_DIR = WARM_ROOT / "runs"  # per-scenario workdirs (under ~/.cache, NOT /tmp which we tmpfs)
SRC_MOUNT = "/tmp/src"  # clean source tree, under a tmpfs so bwrap can make the mountpoint

# Bootstrap only needs the package + its build/lock metadata; skip VCS, build
# artifacts, and venvs. Copying as the current user also normalises ownership so
# bootstrap's `rsync -a` (which preserves owner/group) does not hit EINVAL on a
# mixed-ownership build artifact inside the single-uid user namespace.
_SRCTREE_IGNORE = shutil.ignore_patterns(
    ".git",
    ".venv",
    ".mise",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".build-cache",
    ".repo-audit",
    "dist",
    "*.pyc",
)

# Source-build signatures in mise/python-build output. If any appears, mise fell
# back to compiling CPython from source (the bug-1 failure mode); MISE_PYTHON_COMPILE=0
# is supposed to make that impossible, so seeing it is a hard fail.
_SOURCE_BUILD_MARKERS = (
    "python-build",
    "Installing Python-",
    "BUILD FAILED",
    "no precompiled python",
)


def _log(msg: str) -> None:
    print(f"[smoke] {msg}", flush=True)


def _pinned_python() -> str:
    """The exact `tools.python` pin from mise.toml (e.g. '3.14.4')."""
    data = tomllib.loads(MISE_TOML.read_text())
    pin = data.get("tools", {}).get("python")
    if not isinstance(pin, str) or not re.fullmatch(r"\d+\.\d+\.\d+", pin):
        raise SystemExit(f"mise.toml tools.python must be an exact X.Y.Z pin, got {pin!r}")
    return pin


def _mise_bin() -> str:
    m = shutil.which("mise")
    if not m:
        raise SystemExit("mise not found on PATH")
    return os.path.realpath(m)


def _clean_path() -> str:
    """PATH with every mise install/shim dir removed (so `python3` is the 3.12
    system interpreter and bootstrap takes the mise-install branch), but the dir
    holding the real `mise` binary kept."""
    keep = []
    for p in os.environ.get("PATH", "").split(":"):
        if not p or "/mise/installs/" in p or "/mise/shims" in p:
            continue
        keep.append(p)
    mise_dir = str(Path(_mise_bin()).parent)
    if mise_dir not in keep:
        keep.insert(0, mise_dir)
    for std in ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"):
        if std not in keep:
            keep.append(std)
    return ":".join(keep)


def _run(argv: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(argv, text=True, **kw)


# ── warmup ────────────────────────────────────────────────────────────────────
def warmup(force: bool = False) -> None:
    """Populate the immutable warm cache (online). Idempotent."""
    pin = _pinned_python()
    if force:
        shutil.rmtree(WARM_ROOT, ignore_errors=True)
    WARM_ROOT.mkdir(parents=True, exist_ok=True)

    template_py = WARM_MISE_DATA / "installs" / "python" / pin / "bin" / "python"
    if not template_py.exists():
        _log(
            f"warmup: installing python@{pin} into template (online) + seeding mise download cache"
        )
        WARM_MISE_DATA.mkdir(parents=True, exist_ok=True)
        WARM_MISE_CACHE.mkdir(parents=True, exist_ok=True)
        env = {
            **os.environ,
            "MISE_DATA_DIR": str(WARM_MISE_DATA),
            "MISE_CACHE_DIR": str(WARM_MISE_CACHE),
            "MISE_PYTHON_COMPILE": "0",
        }
        r = _run([_mise_bin(), "install", f"python@{pin}"], env=env)
        if r.returncode != 0 or not template_py.exists():
            raise SystemExit("warmup: mise install failed")
    else:
        _log("warmup: mise template already present")

    if not any(WARM_WHEELHOUSE.glob("editables-*.whl")) or not any(
        WARM_WHEELHOUSE.glob("hatchling-*.whl")
    ):
        _log("warmup: building offline wheelhouse (pip + build backend)")
        WARM_WHEELHOUSE.mkdir(parents=True, exist_ok=True)
        # pip + the PEP 517 build backend + the PEP 660 editable helper (+
        # transitive) so `pip install --no-deps -e .` builds the wheel with
        # PIP_NO_INDEX against this wheelhouse. hatchling pulls `editables` at
        # editable-build time, which is not a declared build-system require.
        r = _run(
            [
                str(template_py),
                "-m",
                "pip",
                "download",
                "--dest",
                str(WARM_WHEELHOUSE),
                "pip",
                "hatchling",
                "editables",
            ],
        )
        if r.returncode != 0:
            raise SystemExit("warmup: wheelhouse build failed")
    else:
        _log("warmup: wheelhouse already present")
    _log(f"warmup complete -> {WARM_ROOT}")


def _ensure_warm() -> None:
    if not (WARM_MISE_DATA / "installs" / "python" / _pinned_python() / "bin" / "python").exists():
        _log("warm cache missing - running warmup (needs network once)")
        warmup()


# ── scenarios ───────────────────────────────────────────────────────────────--
@dataclass
class Scenario:
    key: str
    desc: str
    seed: str  # how to prepare the staging dir before the run
    expect: str  # 'install' (cold), 'reuse', or 'rebuild'


SCENARIOS = [
    Scenario("S1", "cold staging install (empty .mise)", "cold", "install"),
    Scenario("S3", "idempotent re-run (build then re-run)", "warm_mise", "reuse"),
    Scenario("S4", "dangling venv (interpreter removed)", "dangling_venv", "rebuild"),
    Scenario("S5", "version-mismatched venv (built by 3.12)", "mismatch_venv", "rebuild"),
]
# S2 (config integrity) is asserted against the S1 result, not a separate run.
# A "full warm leftover -> reuse" case is exactly S3's second pass (a healthy
# venv can only be built in-place against the staging interpreter path), so it is
# covered by S3 rather than duplicated here.


def _seed_stage(stage: Path, scen: Scenario, pin: str) -> None:
    """Prepare the throwaway staging dir to reproduce the scenario's leftover state."""
    stage.mkdir(parents=True, exist_ok=True)
    mise_dst = stage / ".mise"
    venv = stage / ".venv"
    if scen.seed == "cold":
        return  # empty stage: exercise the real first-install branch
    # warm .mise present for all non-cold scenarios
    shutil.copytree(WARM_MISE_DATA, mise_dst, symlinks=True)
    warm_py = mise_dst / "installs" / "python" / pin / "bin" / "python"
    if scen.seed == "warm_mise":
        return  # .mise present, no .venv: bootstrap builds it the first time
    if scen.seed == "dangling_venv":
        # a real venv, then delete the interpreter it points at -> dangling symlink
        _run([str(warm_py), "-m", "venv", str(venv)], check=True)
        shutil.rmtree(mise_dst / "installs" / "python" / pin, ignore_errors=True)
        # reinstate a clean .mise so the rebuild has a working interpreter to use
        shutil.rmtree(mise_dst, ignore_errors=True)
        shutil.copytree(WARM_MISE_DATA, mise_dst, symlinks=True)
    elif scen.seed == "mismatch_venv":
        _run(["/usr/bin/python3", "-m", "venv", str(venv)], check=True)  # 3.12, != pin


def _clean_srctree(work: Path) -> Path:
    """A clean, single-owner copy of the working tree to feed bootstrap as its
    source (so `rsync -a` inside the userns does not trip on mixed ownership)."""
    src = work / "src"
    shutil.copytree(REPO_ROOT, src, ignore=_SRCTREE_IGNORE)
    return src


def _bwrap_argv(
    stage: Path, home: Path, mise_cache: Path, srctree: Path, scratch: Path, *, unshare_net: bool
) -> list[str]:
    argv = [
        "bwrap",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        # tmpfs over /tmp and /opt so bwrap can create mountpoints whose parent
        # would otherwise be the read-only root bind.
        "--tmpfs",
        "/tmp",
        "--tmpfs",
        "/opt",
        "--ro-bind",
        str(srctree),
        SRC_MOUNT,
        "--bind",
        str(stage),
        STAGE_MOUNT,
        "--bind",
        str(home),
        str(home),
        "--bind",
        str(mise_cache),
        str(mise_cache),
        "--bind",
        str(scratch),
        str(scratch),
        "--uid",
        "0",
        "--gid",
        "0",  # bootstrap.sh requires EUID 0; rootless userns maps us to root
        "--chdir",
        SRC_MOUNT,
    ]
    if unshare_net:
        argv.append("--unshare-net")
    return argv


def _run_bootstrap(
    stage: Path, srctree: Path, scen: Scenario, pin: str, *, unshare_net: bool, full_deps: bool
) -> subprocess.CompletedProcess:
    work = stage.parent
    home = work / "home"
    scratch = work / "scratch"  # writable TMPDIR + pip cache (under ~/.cache, visible in-sandbox)
    for d in (home, scratch):
        d.mkdir(parents=True, exist_ok=True)
    mise_cache = work / "mise-cache"
    if not mise_cache.exists():
        if WARM_MISE_CACHE.exists():
            shutil.copytree(WARM_MISE_CACHE, mise_cache, symlinks=True)
        else:
            mise_cache.mkdir()

    env = {
        "PATH": _clean_path(),
        "HOME": str(home),
        "TMPDIR": str(scratch),
        "MISE_CACHE_DIR": str(mise_cache),
        "MISE_PYTHON_COMPILE": "0",
        "MEETING_SCRIBE_SKIP_GPU_CHECK": "1",
        "MEETING_SCRIBE_NO_SELF_UPDATE": "1",
        "MEETING_SCRIBE_STAGE_ONLY": "1",
        "TERM": "dumb",
    }
    if not full_deps:
        env["MEETING_SCRIBE_STAGE_SKIP_DEPS"] = "1"
        env["PIP_NO_INDEX"] = "1"
        env["PIP_FIND_LINKS"] = str(WARM_WHEELHOUSE)
        env["PIP_CACHE_DIR"] = str(scratch / "pip-cache")
    argv = _bwrap_argv(
        stage, home, mise_cache, srctree, scratch, unshare_net=unshare_net and not full_deps
    )
    argv += [
        "env",
        "-i",
        *[f"{k}={v}" for k, v in env.items()],
        "bash",
        f"{SRC_MOUNT}/bootstrap.sh",
    ]
    return _run(argv, capture_output=True)


# ── assertions ─────────────────────────────────────────────────────────────--
def _staged_venv_version(stage: Path) -> str | None:
    """Interpreter version recorded in the staged venv's pyvenv.cfg.

    Read from the file (not by executing `.venv/bin/python`): the venv's
    interpreter symlink points at the sandbox-only `/opt/...` path, so it dangles
    when inspected from the host. pyvenv.cfg is a plain host-readable file whose
    `version`/`home` are written from the real base interpreter."""
    cfg = stage / ".venv" / "pyvenv.cfg"
    if not cfg.exists():
        return None
    m = re.search(r"^version\s*=\s*(\d+\.\d+\.\d+)", cfg.read_text(), re.MULTILINE)
    return m.group(1) if m else None


def _assert_scenario(
    scen: Scenario, stage: Path, proc: subprocess.CompletedProcess, pin: str
) -> list[str]:
    """Return a list of failure strings (empty == passed)."""
    fails: list[str] = []
    out = proc.stdout + proc.stderr
    if proc.returncode != 0:
        fails.append(f"bootstrap exited {proc.returncode}")
    # healthy venv on the exact pin (structural, from pyvenv.cfg)
    ver = _staged_venv_version(stage)
    if ver != pin:
        fails.append(f"staged venv version is {ver!r}, expected exact pin {pin!r}")
    # and the in-sandbox self-check executed the venv python at the pin
    m = re.search(r"staging path OK \(Python (\d+\.\d+\.\d+)\)", out)
    if not m:
        fails.append("STAGE_ONLY self-check version line not found")
    elif m.group(1) != pin:
        fails.append(f"self-check reported Python {m.group(1)}, expected {pin}")
    # the venv's recorded home must point at the pinned interpreter, not a stale one
    cfg = stage / ".venv" / "pyvenv.cfg"
    if cfg.exists() and f"/python/{pin}/" not in cfg.read_text():
        fails.append(f"venv home does not reference the pinned interpreter {pin}")
    # no source compile (bug-1 class) ever, in any scenario
    for marker in _SOURCE_BUILD_MARKERS:
        if marker in out:
            fails.append(f"source-build signature present: {marker!r}")
    # scenario-specific reuse vs rebuild
    reused = "reusing healthy staging venv" in out
    rebuilt = "rebuilding from scratch" in out
    if scen.expect == "reuse" and not reused:
        fails.append("expected venv REUSE, but it was not reused")
    if scen.expect == "rebuild" and not rebuilt:
        fails.append("expected venv REBUILD, but it was not rebuilt")
    # S2 config integrity, folded onto S1: the resolved version equals the exact
    # pin (already checked above) AND no fuzzy `.mise.toml` shadow exists.
    if scen.key == "S1":
        shadow = REPO_ROOT / ".mise.toml"
        if shadow.exists():
            fails.append(".mise.toml present - a fuzzy pin can shadow mise.toml (bug-1 regression)")
    return fails


def run_matrix(only: str | None, *, unshare_net: bool, full_deps: bool, keep: bool) -> int:
    pin = _pinned_python()
    _ensure_warm()
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    scenarios = [s for s in SCENARIOS if only is None or s.key == only]
    if not scenarios:
        raise SystemExit(f"no scenario matches --only {only!r}")
    results: list[tuple[str, list[str]]] = []
    for scen in scenarios:
        work = Path(tempfile.mkdtemp(prefix=f"{scen.key}-", dir=str(RUNS_DIR)))
        stage = work / "stage"
        try:
            # A cold install inherently fetches the pinned (immutable) precompiled
            # interpreter from GitHub, so it always keeps network even under
            # --prove-offline; the offline proof covers the venv leftover-state
            # scenarios (S3/S4/S5), which are the recurring-bug surface.
            scen_net = unshare_net and scen.seed != "cold"
            _log(
                f"{scen.key}: {scen.desc} (expect {scen.expect}, net={'off' if scen_net else 'on'})"
            )
            srctree = _clean_srctree(work)
            _seed_stage(stage, scen, pin)
            proc = _run_bootstrap(
                stage, srctree, scen, pin, unshare_net=scen_net, full_deps=full_deps
            )
            if scen.key == "S3" and proc.returncode == 0:
                # re-run over the now-built stage; expect a healthy-venv reuse
                proc = _run_bootstrap(
                    stage, srctree, scen, pin, unshare_net=scen_net, full_deps=False
                )
            fails = _assert_scenario(scen, stage, proc, pin)
            results.append((scen.key, fails))
            if fails:
                _log(f"  {scen.key} FAILED:")
                for f in fails:
                    _log(f"    - {f}")
                tail = "\n".join((proc.stdout + proc.stderr).splitlines()[-25:])
                _log(f"  last output:\n{tail}")
            else:
                _log(f"  {scen.key} PASS (venv python {pin})")
        finally:
            if keep:
                _log(f"  workdir kept: {work}")
            else:
                shutil.rmtree(work, ignore_errors=True)

    failed = [k for k, f in results if f]
    _log("=" * 50)
    for k, f in results:
        _log(f"  {k}: {'FAIL' if f else 'pass'}")
    if failed:
        _log(f"FAILED: {', '.join(failed)}")
        return 1
    _log(f"all {len(results)} scenario(s) passed")
    return 0


def online_probe() -> int:
    """Separate, non-gate check: the exact pin is still published precompiled."""
    pin = _pinned_python()
    work = Path(tempfile.mkdtemp(prefix="smoke-probe-"))
    try:
        env = {
            **os.environ,
            "MISE_DATA_DIR": str(work / "data"),
            "MISE_CACHE_DIR": str(work / "cache"),
            "MISE_PYTHON_COMPILE": "0",
        }
        r = _run([_mise_bin(), "install", f"python@{pin}"], env=env)
        ok = (
            r.returncode == 0
            and (work / "data" / "installs" / "python" / pin / "bin" / "python").exists()
        )
        _log(f"online-probe: precompiled python@{pin} {'available' if ok else 'NOT available'}")
        return 0 if ok else 1
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--warmup", action="store_true", help="seed the warm cache (online), then exit")
    ap.add_argument(
        "--force-warmup", action="store_true", help="rebuild the warm cache from scratch"
    )
    ap.add_argument("--only", help="run a single scenario key (e.g. S4)")
    ap.add_argument(
        "--prove-offline",
        action="store_true",
        help="run the matrix under --unshare-net (no network)",
    )
    ap.add_argument(
        "--full-deps",
        action="store_true",
        help="S1 with the real lockfile + `--help` (slow, online)",
    )
    ap.add_argument(
        "--online-probe",
        action="store_true",
        help="check the pin is still published precompiled (not a gate)",
    )
    ap.add_argument("--keep", action="store_true", help="keep scenario workdirs")
    args = ap.parse_args()

    if not shutil.which("bwrap"):
        _log("bwrap not found - cannot run the isolated smoke-test")
        return 2
    if args.warmup or args.force_warmup:
        warmup(force=args.force_warmup)
        if args.warmup:
            return 0
    if args.online_probe:
        return online_probe()
    return run_matrix(
        args.only, unshare_net=args.prove_offline, full_deps=args.full_deps, keep=args.keep
    )


if __name__ == "__main__":
    sys.exit(main())
