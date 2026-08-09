"""Single source of truth for durable DATA-root + model-cache resolution.

CODE / DATA / CONFIG separation
-------------------------------
meeting-scribe treats the **code checkout as disposable** (delete / re-clone /
rebuild the venv / re-pull images freely) while the **DATA** (recorded meetings,
diagnostics, the HuggingFace model cache) and **CONFIG** (``~/.config/meeting-scribe``,
``/var/lib/meeting-scribe``) are durable and must live OUTSIDE the code tree.

Historically the meetings/ and diagnostics/ trees defaulted *inside* the repo
(``PROJECT_ROOT/meetings``), and the HF cache path was resolved a dozen
different ways. This module is the one place that decides where DATA lives, so
every consumer (server, CLI, preflight, migration) agrees.

The durable-root stamp
----------------------
The authoritative DATA root is recorded in a version-independent breadcrumb in
CONFIG (``~/.config/meeting-scribe/data-root``). The resolver reads it ahead of
the compiled default; the migration writes it atomically at cutover (and the
startup "stamp-on-establish" step writes it for a fresh durable root). Because
it lives in durable CONFIG and does not depend on the installed code version,
both a restart and a rollback resolve the same migrated location through it.

Release boundary (two-release rollout)
--------------------------------------
``_COMPILED_DEFAULT_DATA_ROOT`` is the ONLY thing that differs between the two
rollout releases:

* **R1** - compiled default = legacy repo-local: resolver returns the repo, so the
  migration/self-heal is inert (stamp-aware machinery only). R1 is the rollback floor.
* **R2 (current)** - compiled default = ``DURABLE_DATA_ROOT``: the resolved root
  diverges from the legacy location, so the startup self-heal migrates + stamps.
"""

from __future__ import annotations

import os
from pathlib import Path

# Repo root - paths.py lives at src/meeting_scribe/paths.py (mirror config.py).
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Where meetings/diagnostics have historically lived (inside the code tree).
_LEGACY_DATA_ROOT = PROJECT_ROOT

# The durable DATA root for a provisioned appliance.
DURABLE_DATA_ROOT = Path("/data/meeting-scribe")

# The single release-boundary constant (see module docstring). R2: durable root.
# The startup self-heal migrates legacy in-repo DATA here + stamps on first boot.
_COMPILED_DEFAULT_DATA_ROOT = DURABLE_DATA_ROOT

# Canonical HuggingFace model-weight cache (host app + k3s pods share this).
DEFAULT_HF_CACHE_DIR = Path("/data/huggingface")

# Where the appliance bootstrap clones the sibling public repos. CODE is
# disposable (see module docstring), so the operator's checkouts live here,
# OUTSIDE the durable DATA root. ``/data/repos/<name>`` deliberately sits beside
# (not under) the runtime/data dirs ``/data/meeting-scribe``, ``/data/huggingface``,
# ``/data/autosre`` so cloning a repo never collides with a runtime hostPath.
# Overridable via ``MEETING_SCRIBE_REPO_ROOT`` (test harness / non-/data layouts);
# the sddc-cli resolvers honor the same env var.
DEFAULT_REPO_ROOT = Path("/data/repos")


def repo_root() -> Path:
    """Base dir the operator's sibling repo checkouts live under (``/data/repos``)."""
    return Path(os.environ.get("MEETING_SCRIBE_REPO_ROOT", str(DEFAULT_REPO_ROOT))).expanduser()


# Rollback-floor capability marker. The upgrade tooling greps a fetch target's
# copy of this file for this literal; once a stamp exists it refuses any target
# that lacks it (a pre-stamp build that would strand the durable DATA). Do not
# rename without bumping the suffix.
DATA_ROOT_STAMP_CAPABILITY = "DATA_ROOT_STAMP_CAPABILITY_V1"
# First stamp-aware release (R1) - informational; the gate uses the marker above.
DATA_ROOT_STAMP_MIN_VERSION = "2.1.0"


# --------------------------------------------------------------------------
# CONFIG-dir + stamp
# --------------------------------------------------------------------------
def _config_dir() -> Path:
    """``~/.config/meeting-scribe`` (XDG-aware; mirrors settings_store/secret_store)."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "meeting-scribe"


def stamp_file() -> Path:
    """Path to the durable-root stamp breadcrumb (in durable CONFIG)."""
    return _config_dir() / "data-root"


def enrollments_dir() -> Path:
    """Speaker-enrollment WAV cache (XDG/profile-aware, A2c).

    Lives under the CONFIG dir so it honors ``XDG_CONFIG_HOME``: the dev
    sidecar's enrollment WAVs land in its own config tree and never touch
    prod's ``~/.config/meeting-scribe/enrollments``.
    """
    return _config_dir() / "enrollments"


def read_stamp() -> Path | None:
    """Return the stamped durable DATA root, or ``None`` if unstamped/unreadable."""
    try:
        raw = stamp_file().read_text(encoding="utf-8").strip()
    except FileNotFoundError, NotADirectoryError, OSError:
        return None
    return Path(raw) if raw else None


def write_stamp(data_root: Path) -> None:
    """Atomically persist the authoritative durable DATA root (temp + rename)."""
    target = stamp_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(str(data_root), encoding="utf-8")
    os.replace(tmp, target)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def is_inside_project_root(path: Path) -> bool:
    """True if ``path`` resolves inside the code checkout (i.e. not durable)."""
    try:
        path.resolve().relative_to(PROJECT_ROOT)
        return True
    except ValueError:
        return False


def is_writable_dir(root: Path) -> bool:
    """True if ``root`` exists-or-can-be-created AND is writable by this process.

    Walks up to the nearest existing ancestor and checks write permission there,
    so an unprovisioned ``/data/meeting-scribe`` under a root-owned ``/data``
    reports unusable (→ legacy fallback) instead of bricking at mkdir time.
    Shared by the resolver fallback, the boot preflight, the deploy gate, and the
    migration self-heal so they all agree on "usable".
    """
    try:
        probe = root
        while not probe.exists():
            parent = probe.parent
            if parent == probe:
                return False
            probe = parent
        return os.access(probe, os.W_OK)
    except OSError:
        return False


def is_writable_for(root: Path, uid: int, gid: int) -> bool:
    """True if ``root`` (or its nearest existing ancestor) is writable by the
    given uid/gid, judged from stat permission bits.

    The k3s deploy gate runs as whoever invoked the CLI, but the pods write
    their hostPath mounts as the POD identity, so ``os.access`` (current
    process) answers the wrong question there. Root (uid 0) always passes.
    Supplementary groups of ``uid`` are honored when the user is resolvable;
    POSIX ACLs are not consulted (the appliance does not use them).
    """
    if uid == 0:
        return True
    try:
        probe = root
        while not probe.exists():
            parent = probe.parent
            if parent == probe:
                return False
            probe = parent
        st = probe.stat()
    except OSError:
        return False
    if st.st_uid == uid:
        return bool(st.st_mode & 0o200)
    groups = {gid}
    try:
        import grp
        import pwd

        pw = pwd.getpwuid(uid)
        groups.add(pw.pw_gid)
        groups.update(g.gr_gid for g in grp.getgrall() if pw.pw_name in g.gr_mem)
    except KeyError, OSError:
        pass
    if st.st_gid in groups:
        return bool(st.st_mode & 0o020)
    return bool(st.st_mode & 0o002)


# Back-compat internal alias (resolver uses it).
_is_usable = is_writable_dir


def legacy_data_root() -> Path:
    return _LEGACY_DATA_ROOT


def legacy_meetings_dir() -> Path:
    return _LEGACY_DATA_ROOT / "meetings"


# --------------------------------------------------------------------------
# Resolution - the single decision point
# --------------------------------------------------------------------------
def resolve_data_root() -> Path:
    """Resolve the durable DATA root - ALWAYS returns a usable path in the
    normal case (see module docstring + plan Rollout "One contract").

    Order:
      1. ``SCRIBE_DATA_ROOT`` env (explicit operator override).
      2. ``SCRIBE_MEETINGS_DIR`` env → its parent (explicit legacy override; the
         meetings dir itself is honored directly by :func:`meetings_dir`).
      3. Durable-root stamp (authoritative post-migration / post-establish).
      4. Release-scoped compiled default, **iff usable** (exists-or-creatable +
         writable).
      5. Compiled default not usable + legacy repo-local data exists → legacy
         repo-local (safety-net fallback; preflight surfaces remediation).
      6. Otherwise the (unusable) compiled default, which preflight then reports
         (a fresh box that skipped provisioning - correctly a hard error).
    """
    env = os.environ.get("SCRIBE_DATA_ROOT")
    if env:
        return Path(env)

    legacy_env = os.environ.get("SCRIBE_MEETINGS_DIR")
    if legacy_env:
        return Path(legacy_env).parent

    stamp = read_stamp()
    if stamp is not None:
        return stamp

    default = _COMPILED_DEFAULT_DATA_ROOT
    if _is_usable(default):
        return default

    if legacy_meetings_dir().exists():
        return _LEGACY_DATA_ROOT

    return default


def data_root() -> Path:
    return resolve_data_root()


def meetings_dir() -> Path:
    """Authoritative meetings directory.

    ``SCRIBE_MEETINGS_DIR`` (an explicit override of the meetings location, used
    by the dev sidecar + tests) is honored directly to preserve its legacy
    contract; otherwise it is derived from the resolved data root.
    """
    legacy_env = os.environ.get("SCRIBE_MEETINGS_DIR")
    if legacy_env:
        return Path(legacy_env)
    return resolve_data_root() / "meetings"


def diagnostics_dir() -> Path:
    """Persistent diagnostics directory, derived from the resolved data root."""
    return resolve_data_root() / "diagnostics"


# --------------------------------------------------------------------------
# HuggingFace model cache
# --------------------------------------------------------------------------
def hf_cache_dir() -> Path:
    """Canonical HF model-weight cache shared by the host app and the k3s pods.

    ``HF_HOME`` env wins (so an operator override and the pods' mount agree);
    otherwise the canonical ``/data/huggingface``.
    """
    env = os.environ.get("HF_HOME")
    if env:
        return Path(env)
    return DEFAULT_HF_CACHE_DIR


def hf_hub_cache_dir() -> Path:
    """The HF *hub* snapshot dir (where ``models--<repo>`` lands).

    Honors the standard ``HF_HUB_CACHE`` (which points at the hub dir directly),
    else ``<hf_cache_dir>/hub``. Used by model-present checks + deploy gating.
    """
    hub = os.environ.get("HF_HUB_CACHE")
    if hub:
        return Path(hub)
    return hf_cache_dir() / "hub"


def ensure_hf_home_env() -> Path:
    """Pin ``HF_HOME`` in the process environment iff unset, so host-side
    downloads land in the same cache the pods mount. Returns the cache dir.
    """
    cache = hf_cache_dir()
    os.environ.setdefault("HF_HOME", str(cache))
    return cache


# --------------------------------------------------------------------------
# Host-global GPU admission lock (SHARED by prod + dev sidecar)
# --------------------------------------------------------------------------
def gpu_lock_path() -> Path:
    """Path to the host-global GPU admission lock file.

    Deliberately **not** per-profile: the prod ``:443`` instance and the dev
    ``:8080`` sidecar must contend on the *same* file for cross-process GPU
    arbitration, so this ignores the dev ``SCRIBE_DATA_ROOT``/XDG overrides.
    Prefers the operator-owned runtime dir ``/run/meeting-scribe`` (the same
    dir prod already owns for ``helper.sock``); falls back to the *compiled*
    durable data root's ``locks/`` when ``/run`` is unavailable so both
    instances still agree on one path. ``SCRIBE_GPU_LOCK_PATH`` pins it for
    tests (both instances must set the same value).
    """
    env = os.environ.get("SCRIBE_GPU_LOCK_PATH")
    if env:
        return Path(env)
    run_dir = Path("/run/meeting-scribe")
    if run_dir.is_dir():
        return run_dir / "gpu.lock"
    return DURABLE_DATA_ROOT / "locks" / "gpu.lock"
