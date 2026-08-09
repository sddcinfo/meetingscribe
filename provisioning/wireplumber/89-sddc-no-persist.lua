-- Appliance hardening: do NOT persist WirePlumber default node / route /
-- profile or per-stream selections to ~/.local/state/wireplumber.
--
-- Persisted defaults strand phantom devices. On 2026-06-17 a USB
-- speakerphone (Poly Sync 20-M) that had been plugged in once and then
-- removed left an authoritative "default source" pointer behind in
-- ~/.local/state/wireplumber/default-nodes. With the device gone, that
-- stale pointer silently mis-routed meeting capture. Per-user home state
-- like that is invisible to the repo and to git, accretes one entry per
-- device ever attached, and rides along to customer machines.
--
-- With persistence off, default nodes/routes are chosen fresh from device
-- priority on every start, and meeting-scribe's own routing
-- (audio_meeting_mic_node + reconcile at meeting start) stays the single
-- source of truth for which device feeds ASR.
--
-- Ordering: 40-device-defaults.lua / 40-stream-defaults.lua define these
-- property tables (persistence ON); 90-enable-all.lua calls .enable()
-- which reads them. This drop-in loads between the two (89-), so the
-- modules load with persistence already disabled.

device_defaults.properties["use-persistent-storage"] = false
stream_defaults.properties["restore-props"] = false
stream_defaults.properties["restore-target"] = false
