#!/usr/bin/env bash
# meeting-scribe bootstrap - thin launcher for the all-delladmin, k3s-only appliance.
#
# git clone https://github.com/sddcinfo/meetingscribe.git
# cd meetingscribe
# sudo ./bootstrap.sh
#
# This stub does ONLY what must precede a working operator console, then hands
# off to Python. Everything else - host configuration, both repo clones, both
# venvs, the whole k3s bring-up - runs as the dedicated `delladmin` operator.
# NOTHING runs as the invoking login user; that user is purely a launcher.
#
# Steps:
# 1. root + platform gate
# 2. ensure git + a Python 3.14 interpreter (mise)
# 3. stage this checkout to /opt/meeting-scribe-bootstrap (root-owned,
# world-readable) + build its venv, so `delladmin` can execute the console
# 4. <staged> ensure-operator - create the delladmin account (as root)
# 5. sudo -u delladmin <staged> bootstrap - clone + venvs + provision
#
# `/opt/meeting-scribe-bootstrap` is left in place as the recovery entrypoint.
# Re-running on an installed box is idempotent.

set -euo pipefail

STAGE=/opt/meeting-scribe-bootstrap
OPERATOR=delladmin
# Code-repo root (must match meeting_scribe.paths.repo_root()). The operator
# clones the stack here; only OUR subdirs under /data are ever created/chowned.
REPO_ROOT="${MEETING_SCRIBE_REPO_ROOT:-/data/repos}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

log() { echo "[bootstrap] $*"; }
die() { echo "[bootstrap] FATAL: $*" >&2; exit 1; }

# Retry a network-touching command across transient drops on a flaky/captive
# uplink (a dropped connection otherwise aborts the whole bootstrap under set -e).
retry() {
    local n=0 max="${RETRY_MAX:-5}"
    until "$@"; do
        n=$((n + 1))
        if [[ "${n}" -ge "${max}" ]]; then return 1; fi
        log "retry ${n}/${max}: $*"
        sleep $((n * 3))
    done
}

# ── 1. root + platform gate ───────────────────────────────────────
[[ "${EUID}" -eq 0 ]] || die "run as root: sudo ./bootstrap.sh"
[[ "$(uname -s)" == "Linux" ]] || die "Linux required (got $(uname -s))"
if [[ "$(uname -m)" != "aarch64" && "$(uname -m)" != "arm64" ]]; then
    [[ "${MEETING_SCRIBE_FORCE_X86:-0}" == "1" ]] || \
        die "aarch64 required (got $(uname -m)); set MEETING_SCRIBE_FORCE_X86=1 to override"
fi
command -v nvidia-smi >/dev/null 2>&1 || [[ "${MEETING_SCRIBE_SKIP_GPU_CHECK:-0}" == "1" ]] \
    || die "nvidia-smi not found - install the NVIDIA driver stack first (set MEETING_SCRIBE_SKIP_GPU_CHECK=1 for an isolated staging smoke-test)"
command -v apt-get   >/dev/null 2>&1 || die "apt-get not found - this targets Debian/Ubuntu (DGX OS)"

# Forward a GitHub token to mise's attestation API (5000/hr authenticated bucket
# vs 60/hr anonymous per shared-NAT egress IP). Zero scopes needed.
if [[ -z "${GITHUB_TOKEN:-}" && -n "${GH_TOKEN:-}" ]]; then export GITHUB_TOKEN="${GH_TOKEN}"; fi

# ── 2. ensure git + a Python 3.14 (mise) ──────────────────────────
if ! command -v git >/dev/null 2>&1; then
    log "installing git"
    retry env DEBIAN_FRONTEND=noninteractive apt-get install -y git >/dev/null \
        || die "git install failed after retries"
fi

# ── 2a. self-update: refresh THIS clone to latest origin/main, then re-exec ──
# A re-run should pick up the newest bootstrap.sh too, not just the newest Python
# package, so the box is genuinely self-updating from a bare `./bootstrap.sh`.
# We refresh the clone this script lives in and re-exec the updated copy. Guarded
# so it is safe + idempotent:
#   - only OUR public clone (origin matches), never a foreign dir
#   - only a clean tree (never clobber a developer's local edits)
#   - skipped for the local-seed rebuild (it tests the on-disk checkout, not public)
#   - one-shot via a sentinel so the re-exec never loops
#   - best-effort: an offline / failed fetch just runs the current version
PUBLIC_URL="https://github.com/sddcinfo/meetingscribe.git"
if [[ "${MEETING_SCRIBE_SELF_UPDATED:-0}" != "1" \
      && "${MEETING_SCRIBE_NO_SELF_UPDATE:-0}" != "1" \
      && "${MEETING_SCRIBE_SEED_LOCAL:-0}" != "1" \
      && -d "${SCRIPT_DIR}/.git" ]]; then
    # safe.directory: this runs as root over a clone the operator (delladmin) may
    # own, which would otherwise trip git's dubious-ownership guard.
    self_git=(git -c "safe.directory=${SCRIPT_DIR}" -C "${SCRIPT_DIR}")
    origin="$("${self_git[@]}" remote get-url origin 2>/dev/null || true)"
    if [[ "${origin%.git}" == "${PUBLIC_URL%.git}" ]]; then
        if [[ -n "$("${self_git[@]}" status --porcelain --untracked-files=no 2>/dev/null)" ]]; then
            log "self-update: local changes in ${SCRIPT_DIR}; running this version as-is"
        elif retry "${self_git[@]}" fetch --depth 1 origin main; then
            local_head="$("${self_git[@]}" rev-parse HEAD 2>/dev/null || true)"
            remote_head="$("${self_git[@]}" rev-parse origin/main 2>/dev/null || true)"
            if [[ -n "${remote_head}" && "${local_head}" != "${remote_head}" ]]; then
                log "self-update: ${local_head:0:12} -> ${remote_head:0:12}; re-running updated bootstrap.sh"
                "${self_git[@]}" reset --hard origin/main
                exec env MEETING_SCRIBE_SELF_UPDATED=1 bash "${SCRIPT_DIR}/bootstrap.sh" "$@"
            fi
            log "self-update: already at latest (${local_head:0:12})"
        else
            log "self-update: fetch failed (offline?); running this version as-is"
        fi
    fi
fi

# ── 2b. sidecar staging gate (fail fast, before the staging venv build) ──
# A local seed (MEETING_SCRIBE_SEED_LOCAL=1) publishes THIS checkout into /data.
# Refuse unless the exact commit being published is already running on the dev
# sidecar checkout, so every /data publish is forced through the sidecar (stage
# + validate on :8080) first. Compares HEADs only (the agreed strictness).
# Bypass with MEETING_SCRIBE_SKIP_SIDECAR_GATE=1, which logs loudly. Placed here
# (before the minutes-long staging venv build) so a blocked publish fails fast.
# We run as root over operator-owned clones, so each rev-parse pins safe.directory.
if [[ "${MEETING_SCRIBE_SEED_LOCAL:-0}" == "1" ]]; then
    DEV_SIDECAR_REPO="${REPO_ROOT}/meetingscribe-dev"
    if [[ "${MEETING_SCRIBE_SKIP_SIDECAR_GATE:-0}" == "1" ]]; then
        log "WARNING: MEETING_SCRIBE_SKIP_SIDECAR_GATE=1 - bypassing the sidecar staging gate; publishing code to /data that the sidecar has NOT validated"
    elif [[ -d "${DEV_SIDECAR_REPO}/.git" ]]; then
        SRC_HEAD="$(git -c "safe.directory=${SCRIPT_DIR}" -C "${SCRIPT_DIR}" rev-parse HEAD 2>/dev/null || echo unknown)"
        DEV_HEAD="$(git -c "safe.directory=${DEV_SIDECAR_REPO}" -C "${DEV_SIDECAR_REPO}" rev-parse HEAD 2>/dev/null || echo unknown)"
        if [[ "${SRC_HEAD}" == "unknown" || "${SRC_HEAD}" != "${DEV_HEAD}" ]]; then
            die "sidecar staging gate: this checkout (${SRC_HEAD:0:8}) does not match the dev sidecar (${DEV_HEAD:0:8}). Stage it on the sidecar first (sync ${DEV_SIDECAR_REPO} to ${SRC_HEAD:0:8}, validate on :8080), then re-run. Override with MEETING_SCRIBE_SKIP_SIDECAR_GATE=1."
        fi
        log "sidecar staging gate: OK (sidecar runs ${SRC_HEAD:0:8})"
    else
        die "sidecar staging gate: no dev sidecar checkout at ${DEV_SIDECAR_REPO} to validate against. Set up the sidecar first, or override with MEETING_SCRIBE_SKIP_SIDECAR_GATE=1."
    fi
fi

# Resolve a Python >= 3.14 for the staging venv. Prefer the system python when it
# is new enough; otherwise install mise (root) and let it provide python@3.14.
PYBIN=""
if command -v python3 >/dev/null 2>&1 && \
   python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,14) else 1)' 2>/dev/null; then
    PYBIN="$(command -v python3)"
fi

# ── 3. stage source + build the staging venv ──────────────────────
log "staging source to ${STAGE}"
mkdir -p "${STAGE}"
# Copy the checkout (sans build artifacts + git noise) so delladmin can read it.
# Exclude BOTH .venv and .mise from --delete so the staged interpreter and venv
# persist together across re-runs. Wiping .mise (reinstalled each run) while
# keeping .venv left the venv pointing at a now-deleted interpreter, so the next
# run's `python -m venv` died on a dangling .venv/bin/python.
rsync -a --delete --exclude '.venv' --exclude '.mise' --exclude '.git' "${SCRIPT_DIR}/" "${STAGE}/"
chmod -R a+rX "${STAGE}"

if [[ -z "${PYBIN}" ]]; then
    if ! command -v mise >/dev/null 2>&1; then
        log "installing mise (for python@3.14)"
        # Download the installer to a file (retrying) before running it, so a
        # mid-stream drop does not feed a truncated script to sh.
        retry curl -fsSL https://mise.jdx.dev/install.sh -o /tmp/mise-install.sh \
            || die "mise installer download failed after retries"
        MISE_INSTALL_PATH=/usr/local/bin/mise sh /tmp/mise-install.sh
        rm -f /tmp/mise-install.sh
    fi
    # Install the interpreter INTO the staging dir, not root's ~/.local/share/mise.
    # The staging venv is executed by the delladmin operator at hand-off, and
    # delladmin cannot traverse /root, so a venv whose python lives under /root
    # fails with "Permission denied". Keeping it under ${STAGE} (chmod a+rX below)
    # makes the venv runnable as the operator.
    export MISE_DATA_DIR="${STAGE}/.mise"
    # Never build CPython from source. A source build needs a full C toolchain +
    # headers (openssl, bz2, ffi, readline, ncurses) that a customer box lacks,
    # so it fails late and noisily mid-compile. With compile disabled, a missing
    # precompiled build fails fast and clearly instead. The exact pin in
    # mise.toml resolves to a precompiled aarch64 build.
    export MISE_PYTHON_COMPILE=0
    log "mise install (python from mise.toml, precompiled-only) -> ${MISE_DATA_DIR}"
    # `mise install` pulls the interpreter from GitHub releases; retry the drop.
    ( cd "${STAGE}" && { mise trust >/dev/null 2>&1 || true; retry mise install; } ) \
        || die "mise install failed after retries"
    PYBIN="$(cd "${STAGE}" && mise where python)/bin/python"
fi
[[ -x "${PYBIN}" ]] || die "could not resolve a Python 3.14 interpreter"

# Reuse a healthy staging venv across re-runs (the heavy CUDA lockfile install
# is cached in it), but rebuild deterministically when it is missing, dangling,
# or built against a different interpreter than the current PYBIN (a python pin
# bump or a manual interpreter wipe leaves .venv/bin/python pointing at a path
# that no longer exists, and `python -m venv` over it dies with
# "No such file or directory: .venv/bin/python"). Reuse only when the venv's
# interpreter still executes AND resolves to exactly the current PYBIN.
log "building staging venv at ${STAGE}/.venv (${PYBIN})"
if [[ -x "${STAGE}/.venv/bin/python" ]] \
   && "${STAGE}/.venv/bin/python" -c '' 2>/dev/null \
   && [[ "$(readlink -f "${STAGE}/.venv/bin/python" 2>/dev/null)" == "$(readlink -f "${PYBIN}" 2>/dev/null)" ]]; then
    log "reusing healthy staging venv"
else
    [[ -e "${STAGE}/.venv" ]] && log "staging venv missing/stale/mismatched - rebuilding from scratch"
    rm -rf "${STAGE}/.venv"
    "${PYBIN}" -m venv "${STAGE}/.venv"
fi
# pip itself resumes partial downloads and retries internally; the shell retry
# here just covers a fully-dropped connection to PyPI.
retry "${STAGE}/.venv/bin/pip" install --upgrade --quiet pip \
    || die "pip self-upgrade failed after retries"
if [[ "${MEETING_SCRIBE_STAGE_SKIP_DEPS:-0}" == "1" ]]; then
    # Isolated staging smoke-test: prove venv creation + the editable install
    # without the gigabyte CUDA/torch lockfile (the recurring bug is in venv
    # creation, not dependency resolution). Harness preseeds a pip wheelhouse.
    log "STAGE_SKIP_DEPS: editable install only (skipping requirements.lock)"
    "${STAGE}/.venv/bin/pip" install --quiet --no-deps -e "${STAGE}" \
        || die "staging editable install failed"
elif [[ -f "${STAGE}/requirements.lock" ]] && \
   "${STAGE}/.venv/bin/pip" install --quiet -r "${STAGE}/requirements.lock" && \
   "${STAGE}/.venv/bin/pip" install --quiet --no-deps -e "${STAGE}"; then
    log "staging venv installed via requirements.lock"
else
    log "lockfile path unavailable - plain editable install"
    "${STAGE}/.venv/bin/pip" install -e "${STAGE}"
fi
# World-traversable + executable so delladmin can run the console (covers the
# venv AND the in-staging mise interpreter the venv may reference).
chmod -R a+rX "${STAGE}"

# Invoke via `python3 -m meeting_scribe` (not the console wrapper) so a truncated
# editable-install wrapper can never block the hand-off.
STAGED_PY="${STAGE}/.venv/bin/python3"

# Isolated staging smoke-test stop point: verify the staged console is usable,
# then exit 0 BEFORE the operator handoff (no delladmin / clone / k3s / GPU). The
# self-check is graded by whether the heavy deps were installed.
if [[ "${MEETING_SCRIBE_STAGE_ONLY:-0}" == "1" ]]; then
    if [[ "${MEETING_SCRIBE_STAGE_SKIP_DEPS:-0}" == "1" ]]; then
        # No-deps editable install: prove the package imports + its metadata is
        # registered (a usable handoff target), not merely that the interpreter runs.
        "${STAGED_PY}" -c 'import meeting_scribe, importlib.metadata as m; print(m.version("meeting-scribe"))' >/dev/null \
            || die "STAGE_ONLY: staged meeting_scribe import / metadata check failed"
    else
        "${STAGED_PY}" -m meeting_scribe --help >/dev/null || die "STAGE_ONLY: staged console --help failed"
    fi
    log "STAGE_ONLY: staging path OK ($("${STAGED_PY}" -V)); stopping before operator handoff"
    exit 0
fi

# ── 3.5 local-seed (refresh REBUILD: test THIS checkout, not a release) ──
# With MEETING_SCRIBE_SEED_LOCAL=1 the operator clones from the dev checkouts on
# this box instead of the public release - so a local rebuild validates the exact
# code under test. Stage meetingscribe + every sibling checkout (with .git, sans
# venv) to a world-readable seed dir delladmin can clone from; repos without a
# local sibling fall back to the public release per-repo.
SEED_ENV=()
if [[ "${MEETING_SCRIBE_SEED_LOCAL:-0}" == "1" ]]; then
    SEED=/opt/meeting-scribe-seed
    log "local-seed: staging dev checkouts to ${SEED}"
    # rsync creates only the leaf dir, not ${SEED} itself, so make the parent
    # first (a fresh box has no /opt/meeting-scribe-seed yet).
    mkdir -p "${SEED}"
    rsync -a --delete --exclude '.venv' "${SCRIPT_DIR}/" "${SEED}/meetingscribe/"
    for sib in autosre sddc-cli autoswe provisioning; do
        if [[ -d "${SCRIPT_DIR}/../${sib}/.git" ]]; then
            rsync -a --delete --exclude '.venv' "${SCRIPT_DIR}/../${sib}/" "${SEED}/${sib}/"
        else
            log "WARN: no sibling ../${sib} checkout - ${sib} will seed from public"
        fi
    done
    chmod -R a+rX "${SEED}"
    # rsync -a preserves the source (developer) ownership, but the operator
    # clones the seed; git refuses a clone whose source is owned by another user
    # (dubious ownership, exit 128). Hand the seed to the operator so the clone
    # works.
    chown -R "${OPERATOR}:${OPERATOR}" "${SEED}"
    SEED_ENV=("MEETING_SCRIBE_SEED_DIR=${SEED}")
fi

# ── 4. create the operator account (as root) ──────────────────────
log "ensure-operator (${OPERATOR})"
"${STAGED_PY}" -m meeting_scribe ensure-operator --target "${OPERATOR}"

# ── 4.5 operator-owned code-repo root (only OUR subdirs under /data) ──
# /data is root-owned and may host unrelated work; create just ${REPO_ROOT}
# (idempotent, scoped, non-recursive) so the delladmin hand-off can clone the
# stack into it. Hand any install.sh-made meetingscribe clone to the operator.
log "ensuring code-repo root ${REPO_ROOT} (owner ${OPERATOR})"
install -d -o "${OPERATOR}" -g "${OPERATOR}" -m 0775 "${REPO_ROOT}"
if [[ -d "${REPO_ROOT}/meetingscribe/.git" ]]; then
    chown -R "${OPERATOR}:${OPERATOR}" "${REPO_ROOT}/meetingscribe"
fi

# ── 5. hand off to the operator runner ────────────────────────────
# bootstrap (as delladmin): clone the stack + build venvs, then os.execv the
# operator console for `provision`. Forward the offline/diarization knobs.
BOOTSTRAP_ARGS=()
[[ "${MEETING_SCRIBE_OFFLINE:-0}"     == "1" ]] && BOOTSTRAP_ARGS+=(--offline)
[[ "${MEETING_SCRIBE_DIARIZATION:-0}" == "1" ]] && BOOTSTRAP_ARGS+=(--enable-diarization)
# Code-only redeploy (clone + venvs + shims, skip provision) for an already
# provisioned box: the k3s backends + models stay untouched.
[[ "${MEETING_SCRIBE_NO_PROVISION:-0}" == "1" ]] && BOOTSTRAP_ARGS+=(--no-provision)

OP_UID="$(id -u "${OPERATOR}")"
log "handing off to ${OPERATOR}: meeting-scribe bootstrap ${BOOTSTRAP_ARGS[*]}"
exec sudo -u "${OPERATOR}" \
    env \
        "XDG_RUNTIME_DIR=/run/user/${OP_UID}" \
        "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/${OP_UID}/bus" \
        "MEETING_SCRIBE_NO_REEXEC=1" \
        "MEETING_SCRIBE_REPO_ROOT=${REPO_ROOT}" \
        "${SEED_ENV[@]}" \
        ${GITHUB_TOKEN:+"GITHUB_TOKEN=${GITHUB_TOKEN}"} \
        ${HF_TOKEN:+"HF_TOKEN=${HF_TOKEN}"} \
        "${STAGED_PY}" -m meeting_scribe bootstrap "${BOOTSTRAP_ARGS[@]}"
