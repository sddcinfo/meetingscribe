"""Chart-pinned Service ClusterIPs per stack + the pod hostPath identity.

The pin tables feed ``_core._ensure_pinned_clusterips`` (the pre-helm guard);
see :mod:`meeting_scribe.cluster_ips` for the registry rationale. The scribe
pins derive from the constants the app dials; the autosre browser/dropbox
pins have no host-side consumer in this repo, so the literals live here and
the cross-repo registry (``sddc k3s validate``) holds the contract.
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from meeting_scribe import cluster_ips
from meeting_scribe.k3s._core import K3S_NAMESPACE, K3S_RELEASE

AUTOSRE_NS = "autosre"


def _ip_of(url: str) -> str:
    """Host part of a cluster_ips constant ("http://10.96.0.22:8002" -> "10.96.0.22")."""
    host = urlsplit(url).hostname
    assert host is not None
    return host


SCRIBE_PINS: dict[tuple[str, str], str] = {
    (K3S_NAMESPACE, f"{K3S_RELEASE}-pyannote"): _ip_of(cluster_ips.K3S_DIARIZE_URL),
    (K3S_NAMESPACE, f"{K3S_RELEASE}-tts"): _ip_of(cluster_ips.K3S_TTS_URL),
    (K3S_NAMESPACE, f"{K3S_RELEASE}-vllm-asr"): _ip_of(cluster_ips.K3S_ASR_URL),
    (K3S_NAMESPACE, f"{K3S_RELEASE}-tts-trial"): _ip_of(cluster_ips.K3S_TTS_TRIAL_URL),
}

AUTOSRE_PINS: dict[tuple[str, str], str] = {
    (AUTOSRE_NS, "autosre-vllm-local"): _ip_of(cluster_ips.K3S_TRANSLATE_URL),
    (AUTOSRE_NS, "autosre-proxy"): "10.96.0.31",
    (AUTOSRE_NS, "autosre-codex-proxy"): "10.96.0.32",
    (AUTOSRE_NS, "autosre-browser"): "10.96.0.33",
    (AUTOSRE_NS, "autosre-dropbox"): "10.96.0.34",
}


def pod_runtime_identity() -> tuple[int, int]:
    """Uid/gid the chart pods write hostPath mounts as.

    Resolution mirrors the autosre deploy's runAsUser derivation, extended for
    non-operator invocations: SDDC_OPERATOR_UID env override first, else the
    owner of the durable DATA root (the appliance operator the pods run as,
    e.g. delladmin), else the invoking uid (fresh box, data root not yet
    provisioned: the invoker IS the operator there).
    """
    from meeting_scribe import paths

    uid_env = os.environ.get("SDDC_OPERATOR_UID")
    if uid_env:
        uid = int(uid_env)
        return uid, uid
    try:
        st = paths.data_root().stat()
        return st.st_uid, st.st_gid
    except OSError:
        return os.getuid(), os.getgid()
