#!/usr/bin/env bash
# meeting-scribe one-command installer for a fresh DGX-OS GB10 appliance.
#
#   curl -fsSL -O https://raw.githubusercontent.com/sddcinfo/meetingscribe/main/install.sh
#   sudo HF_TOKEN=hf_xxx bash install.sh
#
# It does the bare minimum a brand-new box needs, then hands off to the repo's
# bootstrap.sh (operator account + venvs + provision). It is SIMPLE on purpose:
# everything past the clone is Python.
#
# Versionless: the public repo is wipe-and-republished, so its `main` HEAD is
# "latest". A re-run wipe-and-replaces our clone (fetch + hard-reset to
# origin/main); it never `git pull`s and never resolves a tag. It only ever
# touches OUR content under /data (identity-gated): a foreign clone or a non-git
# dir sitting at the target path aborts the install rather than being clobbered.

set -euo pipefail

# Code-repo root (must match meeting_scribe.paths.repo_root() + bootstrap.sh).
REPO_ROOT="${MEETING_SCRIBE_REPO_ROOT:-/data/repos}"
URL="https://github.com/sddcinfo/meetingscribe.git"
DEST="${REPO_ROOT}/meetingscribe"

log() { echo "[install] $*"; }
die() { echo "[install] FATAL: $*" >&2; exit 1; }

# Retry a network-touching command across transient drops on a flaky/captive
# uplink (the failure mode that motivated this: a connection that dies partway
# through aborts the whole install under `set -e`).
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
[[ "${EUID}" -eq 0 ]] || die "run as root: sudo HF_TOKEN=hf_xxx bash install.sh"
[[ "$(uname -s)" == "Linux" ]] || die "Linux required (got $(uname -s))"
if [[ "$(uname -m)" != "aarch64" && "$(uname -m)" != "arm64" ]]; then
    [[ "${MEETING_SCRIBE_FORCE_X86:-0}" == "1" ]] || \
        die "aarch64 required (got $(uname -m)); set MEETING_SCRIBE_FORCE_X86=1 to override"
fi
command -v nvidia-smi >/dev/null 2>&1 || die "nvidia-smi not found - install the NVIDIA driver stack first"
command -v apt-get   >/dev/null 2>&1 || die "apt-get not found - this targets Debian/Ubuntu (DGX OS)"

# Forward a GitHub token to the mise attestation API if present (higher rate limit).
if [[ -z "${GITHUB_TOKEN:-}" && -n "${GH_TOKEN:-}" ]]; then export GITHUB_TOKEN="${GH_TOKEN}"; fi

# ── 2. ensure git + the code-repo root (only OUR dir under /data) ──
if ! command -v git >/dev/null 2>&1; then
    log "installing git"
    retry env DEBIAN_FRONTEND=noninteractive apt-get install -y git >/dev/null \
        || die "git install failed after retries"
fi
install -d "${REPO_ROOT}"

# ── 3. versionless, identity-safe clone/refresh of meetingscribe ──
# On a re-run (wipe-and-reinstall) the existing clone is owned by the delladmin
# operator from the prior install, but this script runs as root: git's
# dubious-ownership guard would make every git call here fail (origin reads as
# empty, the refresh aborts as "not ours"). Mark the path safe for root's git so
# the refresh works. Scoped to this exact path, root-only.
# Array so the multi-word command word-splits without tripping SC2086.
GIT=(git -c "safe.directory=${DEST}")
if [[ -d "${DEST}/.git" ]]; then
    origin="$("${GIT[@]}" -C "${DEST}" remote get-url origin 2>/dev/null || true)"
    # Normalize a trailing .git before comparing so x and x.git match.
    [[ "${origin%.git}" == "${URL%.git}" ]] || \
        die "${DEST} exists but origin is '${origin:-<none>}', not ours; refusing to overwrite."
    log "refreshing ${DEST} to latest origin/main (wipe-and-replace)"
    retry "${GIT[@]}" -C "${DEST}" fetch --depth 1 origin main \
        || die "git fetch failed after retries"
    "${GIT[@]}" -C "${DEST}" reset --hard origin/main
elif [[ -e "${DEST}" ]]; then
    die "${DEST} exists and is not our git clone; refusing to overwrite non-ours content."
else
    log "cloning ${URL} -> ${DEST} (latest main)"
    # Clone into a temp dir and rename on success: an interrupted clone never
    # leaves a half-populated dir at DEST that the next run would refuse.
    staging="${DEST}.cloning"
    rm -rf "${staging}"
    retry git clone --depth 1 "${URL}" "${staging}" || die "git clone failed after retries"
    mv "${staging}" "${DEST}"
fi

# ── 4. hand off to the repo bootstrap (operator + venvs + provision) ──
log "handing off to ${DEST}/bootstrap.sh"
exec bash "${DEST}/bootstrap.sh" "$@"
