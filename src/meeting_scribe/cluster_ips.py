"""Pinned k3s ClusterIPs for the GB10 appliance backends.

The helm charts pin every backend Service to a static ClusterIP, so the
host-side app can dial constants instead of mirroring kubectl lookups into
``.env`` (the old machinery drifted and is gone). The chart values are the
deployed truth; ``tests/test_helm_chart.py`` asserts they match these
constants, and ``sddc k3s validate`` enforces the live cluster against the
same registry.

Registry layout: the k3s service-cidr is ``10.96.0.0/12`` and the pins sit in
the allocator's lower band (``10.96.0.0/24``), which dynamic assignment
prefers to avoid (upper-band first, so collision risk is low but not zero;
the deploy wrapper checks each pin is free before applying charts).
``10.96.0.1`` is the kubernetes API Service and ``10.96.0.10`` is kube-dns.
Scheme: tens digit = namespace (2x meeting-scribe, 3x autosre), units digit
= port suffix. ``spec.clusterIP`` is immutable: re-pinning requires Service
delete + recreate, which the deploy wrapper self-heals.

Env vars (``SCRIBE_*_URL``) still override these defaults for ad-hoc
experiments; nothing writes them automatically anymore.
"""

from __future__ import annotations

K3S_DIARIZE_URL = "http://10.96.0.21:8001"
K3S_TTS_URL = "http://10.96.0.22:8002"
K3S_ASR_URL = "http://10.96.0.23:8003"
K3S_TTS_TRIAL_URL = "http://10.96.0.29:8012"

# Shared autosre coder/translation vLLM (autosre namespace, autosre chart).
K3S_TRANSLATE_URL = "http://10.96.0.30:8010"
