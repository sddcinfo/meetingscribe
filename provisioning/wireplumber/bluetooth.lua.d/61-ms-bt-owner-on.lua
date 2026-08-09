-- Operator-only re-enable of the bluez audio monitor.
--
-- The system default (60-ms-bt-owner-off.lua in /etc) disables the bluez
-- monitor for every user so nothing races the operator for the glasses
-- A2DP endpoint. This file is installed ONLY into the operator's ~/.config,
-- so it turns the monitor back on for the operator alone, leaving the greeter
-- and any dev login disabled. The operator ends up the SOLE bluez owner.
--
-- ORDERING IS LOAD-BEARING. WP 0.4 does NOT defer bluez_monitor.enable() to
-- after all fragments: 90-enable-all.lua calls it at fragment position 90.
-- So the enable flag is read at 90, and any assignment after 90 is ignored.
-- This override must therefore load AFTER 60 (to beat the system-default
-- false) and BEFORE 90 (so enable() sees true). 61 satisfies both. A 99-
-- name (after 90) silently no-ops: enable() already bailed on the false.
--
-- with-logind stays off: the operator is a seatless lingering user, and
-- logind seat-arbitration would otherwise disable this monitor for it too.
bluez_monitor.enabled = true
bluez_monitor.properties = bluez_monitor.properties or {}
bluez_monitor.properties["with-logind"] = false

-- Restrict the operator's bluez to A2DP SOURCE only. We send TTS to the
-- glasses (an A2DP sink); we deliberately do NOT take a mic from them. The
-- HFP roles are dropped on purpose: on connect the GO3 initiates HFP, and
-- WP 0.4's native HFP backend (there is no ofono/modem here) receives its AT
-- command stream (AT+NREC, AT+CCWA) and WEDGES the entire WirePlumber, which
-- takes the A2DP sink down with it. Confirmed live: the wedge appeared right
-- after those AT lines in the operator's journal. A2DP-source-only keeps the
-- glasses output-only (matching the product decision) and avoids the wedge.
bluez_monitor.properties["bluez5.roles"] = "[ a2dp_source ]"
