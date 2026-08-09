"""meeting-scribe-net: always-on network daemon.

A small, long-running systemd unit (``meeting-scribe-net.service``)
that owns the WiFi state machine - AP bring-up, STA reconciliation,
WGCF autoconnect watchdog, captive HTTP on :80, and a minimal admin
UI on :8443 for WAN/WARP management. Boots in <15 s independent of
the main ``meeting-scribe.service`` (which gates on k3s pod
readiness, potentially 8+ min cold).

Reuses ``meeting_scribe.wifi``, ``meeting_scribe.wifi_wan``,
``meeting_scribe.wifi_coord``, and ``meeting_scribe.wifi_sta`` modules
in-place - no code duplication. The daemon is a thin orchestration
layer that wires the same library code into a different process
lifecycle.

Entry point: ``python -m meeting_scribe.net_daemon serve``.
"""

from __future__ import annotations
