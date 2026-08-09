"""Glasses A2DP sink self-heal: verify the real PipeWire node, never trust a
BlueZ connect *request*.

Even with single-owner WirePlumber (the operator is the sole bluez + alsa
monitor owner - see ``cli/host_setup._install_glasses_bt_ownership`` and
``cli/host_setup.install_glasses_audio_owner_fragments``), a stale profile
negotiation, a WirePlumber restart racing the BlueZ reconnect, or a dropped
A2DP renegotiation can leave the GO3 connected at the BlueZ layer with no
``bluez_output.<mac>`` Audio/Sink node in PipeWire - TTS then silently has
nowhere to play. This module is the runtime self-heal for that gap: it always
re-derives the sink from a live ``pw-dump``, the same way the iOS glasses
integration verifies a real node rather than trusting that a connect request
succeeded.

Remediation paths, chosen by what is actually missing:

* The GO3 is known but reports BlueZ ``Connected: no`` (powered off then on,
  or an explicit disconnect). Wake it with the proven
  ``org.bluez.Device1.ConnectProfile`` on the A2DP-sink UUID, then re-probe.
  No bond is required (the GO3 pairs ``Trusted: yes / Bonded: no``). This is
  the branch the old reconcile lacked: it returned ``action="none"`` the
  instant it saw ``Connected: no`` and so could never bring a disconnected
  GO3 up, which was the reported "powered on but no TTS output" symptom.
  Repeated failures back off exponentially so a GO3 left switched off does
  not draw a ConnectProfile every tick.
* The bluez device is connected and PipeWire has registered it (a bluez5
  Audio/Device object exists) but the A2DP sink node specifically is absent -
  the profile just needs re-negotiating. Kick it with
  ``org.bluez.Device1.ConnectProfile`` on the A2DP-sink UUID.
* PipeWire has no bluez5 device for the MAC at all despite BlueZ reporting it
  connected - the operator's WirePlumber never picked up the bluez monitor
  (missed fragment load, or the monitor crashed). No amount of ConnectProfile
  fixes that; only a ``systemctl --user restart wireplumber`` reloads the
  monitor. This is the ONLY case that touches WirePlumber, and it is a
  targeted user-service restart, never the wider PipeWire stack. It fires only
  on a PROVEN global monitor failure (NO bluez5 device for any mac, not just
  this one) and at most once per cooldown window, so a single-device profile
  hiccup, or a live meeting's mic + room sink, is never disrupted by a restart.

Gated to the PROD instance (``SCRIBE_INSTANCE=dev`` never touches the device -
same convention as ``runtime/gpu_admission.py``) and to non-splat radio
ownership (:mod:`meeting_scribe.radio_claim`), the same fences
:mod:`meeting_scribe.glasses_display` already applies to the display unit.

Best-effort throughout, matching every other reconcile in this codebase:
:func:`ensure_glasses_audio_sink` never raises into its caller.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# BlueZ "Audio Sink" service class UUID - the A2DP profile role an accessory
# such as the GO3 registers to receive playback audio. ConnectProfile with
# this UUID re-drives only the A2DP negotiation; it never touches HFP (the
# operator's bluez5.roles are already pinned to a2dp_source-only, see
# provisioning/wireplumber/bluetooth.lua.d/61-ms-bt-owner-on.lua).
_A2DP_SINK_UUID = "0000110b-0000-1000-8000-00805f9b34fb"

# Single-adapter appliance: the GB10's one onboard Bluetooth controller is
# always hci0, so the BlueZ D-Bus object path can be built without a discovery
# round trip.
_BLUEZ_ADAPTER = "hci0"

# Minimum gap between WirePlumber restarts. A restart drops every sink (the
# server mic + room speaker during a meeting), so even on a genuine global
# monitor failure it must be rare, not once per connector tick. Monotonic math.
_WIREPLUMBER_RESTART_COOLDOWN_S = 300.0

# Connect-retry backoff for a disconnected device: base delay after the first
# failure, doubling each subsequent failure, capped. Keeps a GO3 left switched
# off from drawing a ConnectProfile on every ~25s connector tick. The 120s
# ceiling (was 600s) bounds worst-case reconnect latency for a GO3 powered on
# after a long-off period to ~2 minutes rather than up to 10.
_CONNECT_BACKOFF_BASE_S = 25.0
_CONNECT_BACKOFF_MAX_S = 120.0

# Module-level backoff/cooldown state (monotonic timestamps). Plain globals: the
# connector loop is a single serialized caller, so no lock is needed. Reset when
# the sink goes healthy.
_last_wireplumber_restart_ts = 0.0
_connect_backoff_failures = 0
_connect_next_attempt_ts = 0.0


def _connect_backoff_delay(failures: int) -> float:
    """Capped exponential backoff after ``failures`` consecutive failed connects."""
    if failures <= 0:
        return 0.0
    return min(_CONNECT_BACKOFF_BASE_S * (2 ** (failures - 1)), _CONNECT_BACKOFF_MAX_S)


def _meeting_is_recording() -> bool:
    """True when a meeting is actively recording.

    A WirePlumber restart would drop the server-mic capture and the room sink
    mid-meeting, so this gates the restart together with the global-failure
    proof: while a meeting records, only a confirmed global monitor failure
    (which has already broken every sink anyway) may authorise a restart.
    """
    from meeting_scribe.runtime import state

    return state.current_meeting is not None


@dataclass(frozen=True)
class GlassesAudioReconcileResult:
    """Outcome of one :func:`ensure_glasses_audio_sink` pass.

    ``action`` is one of:

    * ``"none"`` - already healthy (connected with a live A2DP sink node).
    * ``"connect_disconnected"`` - the device reported BlueZ ``Connected: no``
      and a ConnectProfile A2DP nudge was issued to wake it. The ``connected``
      field says whether that worked. The branch the old reconcile lacked.
    * ``"connect_backoff"`` - disconnected, but within the exponential backoff
      window after repeated failed connects, so no attempt was made this pass.
    * ``"connect_profile"`` - connected but no A2DP sink node; the profile was
      re-negotiated.
    * ``"restart_wireplumber"`` - connected, no sink, and NO bluez5 device for
      any mac (a proven global monitor failure); WirePlumber was restarted.
    * ``"restart_wireplumber_cooldown"`` - a global monitor failure was seen,
      but a WirePlumber restart already ran within the cooldown window, so the
      restart was skipped this pass.
    * ``"restart_wireplumber_deferred"`` - a global monitor failure was seen
      while a meeting is recording; the restart was deferred to protect the
      meeting mic (a source on a separate ALSA monitor that a bluez failure does
      not touch), so glasses audio stays down until the meeting ends.
    * ``"skipped_dev"`` / ``"skipped_splat"`` / ``"no_mac"`` / ``"error"``.
    """

    connected: bool
    sink_present: bool
    sink_node: str | None
    action: str


def _device_object_path(mac: str) -> str:
    return f"/org/bluez/{_BLUEZ_ADAPTER}/dev_{mac.replace(':', '_').upper()}"


def _reconcile_disabled_reason() -> str | None:
    """Return the skip reason, or ``None`` when the reconcile should run."""
    if os.environ.get("SCRIBE_INSTANCE") == "dev":
        return "skipped_dev"
    from meeting_scribe import radio_claim

    if radio_claim.splat_owns_radio():
        return "skipped_splat"
    return None


async def _glasses_bt_connected(mac: str) -> bool:
    """Single ``bluetoothctl info <mac>`` probe - the same primitive
    ``bt.bt_status_sync`` uses per device, just for one MAC instead of every
    known device."""
    from meeting_scribe.bt import _parse_bluetoothctl_info, _run

    proc = await _run(["bluetoothctl", "info", mac], timeout=4.0)
    if proc.returncode != 0:
        return False
    return bool(_parse_bluetoothctl_info(proc.stdout).get("connected"))


async def _bluez_device_present_in_pipewire(mac: str) -> bool:
    """True when PipeWire's bluez5 monitor has registered a Device object for
    ``mac`` at all, regardless of whether a Sink node exists under it yet.

    Absence here while BlueZ itself reports the device connected is the
    signal that the operator's WirePlumber never loaded the bluez monitor
    (a missed ``61-ms-bt-owner-on.lua``, or the monitor crashed) - a case a
    ``ConnectProfile`` nudge cannot fix, since bluez would have nowhere in
    PipeWire to publish the resulting sink.
    """
    from meeting_scribe.bt import _pw_dump_to_pactl_cards, _run

    dump = await _run(["pw-dump"], timeout=5.0)
    if dump.returncode != 0:
        return False
    return bool(json.loads(_pw_dump_to_pactl_cards(dump.stdout, mac=mac)))


async def _any_bluez5_device_in_pipewire() -> bool:
    """True when PipeWire's bluez5 monitor has registered at least one
    Audio/Device, for ANY mac - i.e. the monitor is loaded.

    A single mac's device object being absent is NOT proof the monitor is
    unloaded: it can be a per-device profile hiccup. Only a total absence of
    every bluez5 device object is evidence the operator's WirePlumber never
    loaded (or crashed) the bluez monitor, the sole condition that justifies a
    ``systemctl --user restart wireplumber``. An unreadable pw-dump returns True
    on purpose: a probe failure must never be mistaken for a global failure and
    escalate to a stack restart.
    """
    from meeting_scribe.bt import _run

    try:
        dump = await _run(["pw-dump"], timeout=5.0)
        if dump.returncode != 0:
            return True
        objects = json.loads(dump.stdout)
    except Exception:
        logger.exception(
            "glasses audio reconcile: pw-dump global scan failed (assuming monitor loaded)"
        )
        return True
    if not isinstance(objects, list):
        return True
    for obj in objects:
        if not isinstance(obj, dict):
            continue
        if obj.get("type") != "PipeWire:Interface:Device":
            continue
        props = (obj.get("info") or {}).get("props") or {}
        if props.get("api.bluez5.address"):
            return True
    return False


async def _probe_glasses_audio(mac: str) -> tuple[bool, bool, str | None]:
    """Read-only: ``(connected, sink_present, sink_node)``.

    Never mutates anything - safe for a diagnostic (``meeting-scribe doctor``)
    to call directly. :func:`ensure_glasses_audio_sink` is the mutating
    counterpart that acts on what this observes. Swallows every error and
    reports "not connected, no sink" rather than raising, matching this
    module's best-effort contract.
    """
    try:
        connected = await _glasses_bt_connected(mac)
        if not connected:
            return False, False, None
        from meeting_scribe import bt

        _source, sink = await bt.bt_resolve_nodes(mac)
        return True, bool(sink), sink
    except Exception:
        logger.exception("glasses audio probe failed for %s (best-effort, not raised)", mac)
        return False, False, None


async def _bt_connect_profile(mac: str) -> bool:
    """Best-effort ``org.bluez.Device1.ConnectProfile`` A2DP-sink nudge.

    ``dbus-send`` over the system bus - the same transport
    ``bt.bt_status_monitor_loop`` already uses for ``dbus-monitor``. A
    non-zero exit is logged, not raised: this is a nudge, not a hard
    requirement, and the next watchdog tick retries.
    """
    proc = await asyncio.create_subprocess_exec(
        "dbus-send",
        "--system",
        "--print-reply",
        "--dest=org.bluez",
        _device_object_path(mac),
        "org.bluez.Device1.ConnectProfile",
        f"string:{_A2DP_SINK_UUID}",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _out, err = await proc.communicate()
    if proc.returncode != 0:
        logger.warning(
            "glasses audio reconcile: ConnectProfile %s failed: %s",
            mac,
            err.decode(errors="replace").strip()[:200],
        )
        return False
    return True


async def _restart_operator_wireplumber() -> bool:
    """Targeted ``systemctl --user restart wireplumber`` - never the wider
    PipeWire stack. Only called when the bluez monitor itself looks unloaded."""
    proc = await asyncio.create_subprocess_exec(
        "systemctl",
        "--user",
        "restart",
        "wireplumber",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _out, err = await proc.communicate()
    if proc.returncode != 0:
        logger.warning(
            "glasses audio reconcile: wireplumber restart failed: %s",
            err.decode(errors="replace").strip()[:200],
        )
        return False
    return True


async def _connect_disconnected(mac: str) -> GlassesAudioReconcileResult:
    """Known GO3 reporting BlueZ ``Connected: no``: wake it, then re-probe.

    Issues the proven ``org.bluez.Device1.ConnectProfile`` A2DP nudge (no bond
    required), then re-probes the real state. Repeated failures back off
    exponentially so a GO3 left switched off is not nudged every tick. This is
    the path the old reconcile was missing: it returned ``"none"`` here and so
    could never bring a powered-off-then-on GO3 up.
    """
    global _connect_backoff_failures, _connect_next_attempt_ts

    now = time.monotonic()
    if now < _connect_next_attempt_ts:
        return GlassesAudioReconcileResult(False, False, None, "connect_backoff")

    await _bt_connect_profile(mac)
    connected, sink_present, sink_node = await _probe_glasses_audio(mac)

    if not connected:
        _connect_backoff_failures += 1
        _connect_next_attempt_ts = now + _connect_backoff_delay(_connect_backoff_failures)
        logger.info(
            "glasses audio reconcile: %s still disconnected after ConnectProfile "
            "(failure %d, next attempt in %.0fs)",
            mac,
            _connect_backoff_failures,
            _connect_backoff_delay(_connect_backoff_failures),
        )
        return GlassesAudioReconcileResult(False, False, None, "connect_disconnected")

    _connect_backoff_failures = 0
    _connect_next_attempt_ts = 0.0
    if sink_present:
        return GlassesAudioReconcileResult(True, True, sink_node, "connect_disconnected")
    # Connected now, but the A2DP sink node has not appeared yet: fall through to
    # the sink-repair branch (renegotiate the profile, or restart on a proven
    # global monitor failure).
    return await _repair_connected_no_sink(mac)


async def _repair_connected_no_sink(mac: str) -> GlassesAudioReconcileResult:
    """Connected at BlueZ but no live A2DP sink node in PipeWire.

    Chooses the repair by what is actually missing and re-probes after the
    mutation so the reported state is fresh:

    * NO bluez5 device for ANY mac (proven global monitor failure): restart
      WirePlumber, at most once per cooldown window - but NOT while a meeting is
      recording. A bluez-monitor failure does not itself kill the server mic (a
      source on a separate ALSA monitor), so a restart mid-meeting would trade a
      working mic for glasses audio; during a recording the restart is deferred
      until the meeting ends.
    * Otherwise (this device's object present, or other bluez5 devices still
      registered): a per-device profile hiccup. Renegotiate this device's A2DP
      profile with ConnectProfile. Never restarts WirePlumber, so a live
      meeting's mic + room sink are untouched.
    """
    global _last_wireplumber_restart_ts

    device_present = await _bluez_device_present_in_pipewire(mac)
    if not device_present and not await _any_bluez5_device_in_pipewire():
        # A WirePlumber restart drops every sink AND the server-mic capture. A
        # dead bluez monitor does not prove the ALSA mic (a source on a separate
        # monitor) is also gone, so during a live recording we never trade a
        # working meeting mic for glasses audio: defer the restart until the
        # meeting ends. The connector keeps ticking and restarts once
        # current_meeting clears; glasses TTS stays down for the rest of that
        # meeting, the correct trade for a transcription appliance.
        if _meeting_is_recording():
            logger.warning(
                "glasses audio reconcile: %s bluez monitor looks unloaded, but a "
                "meeting is recording; deferring the WirePlumber restart to protect the mic",
                mac,
            )
            return GlassesAudioReconcileResult(True, False, None, "restart_wireplumber_deferred")
        now = time.monotonic()
        if now - _last_wireplumber_restart_ts < _WIREPLUMBER_RESTART_COOLDOWN_S:
            logger.warning(
                "glasses audio reconcile: %s monitor looks unloaded, but a "
                "WirePlumber restart ran %.0fs ago (< %.0fs cooldown); skipping",
                mac,
                now - _last_wireplumber_restart_ts,
                _WIREPLUMBER_RESTART_COOLDOWN_S,
            )
            return GlassesAudioReconcileResult(True, False, None, "restart_wireplumber_cooldown")
        logger.warning(
            "glasses audio reconcile: %s connected but no bluez5 device for any mac "
            "in PipeWire (recording=%s) - wireplumber monitor looks unloaded, restarting",
            mac,
            _meeting_is_recording(),
        )
        _last_wireplumber_restart_ts = now
        await _restart_operator_wireplumber()
        connected, sink_present, sink_node = await _probe_glasses_audio(mac)
        return GlassesAudioReconcileResult(
            connected, sink_present, sink_node, "restart_wireplumber"
        )

    logger.info(
        "glasses audio reconcile: %s connected, no A2DP sink node - reconnecting the profile",
        mac,
    )
    await _bt_connect_profile(mac)
    connected, sink_present, sink_node = await _probe_glasses_audio(mac)
    return GlassesAudioReconcileResult(connected, sink_present, sink_node, "connect_profile")


async def ensure_glasses_audio_sink() -> GlassesAudioReconcileResult:
    """One-shot reconcile: verify the glasses' A2DP sink node is really live,
    connect a disconnected GO3, and self-heal when the sink is missing.

    A no-op (action ``"none"``) only when the device is connected and already
    has a live sink node - the common case on every tick. A disconnected device
    is no longer a no-op: it is woken via ConnectProfile (see
    :func:`_connect_disconnected`). Never raises; a caught exception reports
    action ``"error"``.
    """
    global _connect_backoff_failures, _connect_next_attempt_ts

    try:
        skip = _reconcile_disabled_reason()
        if skip is not None:
            return GlassesAudioReconcileResult(False, False, None, skip)

        from meeting_scribe.glasses_display import _resolve_glasses_mac

        mac = _resolve_glasses_mac()
        if not mac:
            return GlassesAudioReconcileResult(False, False, None, "no_mac")

        connected, sink_present, sink_node = await _probe_glasses_audio(mac)
        if not connected:
            return await _connect_disconnected(mac)
        if sink_present:
            _connect_backoff_failures = 0
            _connect_next_attempt_ts = 0.0
            return GlassesAudioReconcileResult(True, True, sink_node, "none")

        return await _repair_connected_no_sink(mac)
    except Exception:
        logger.exception("glasses audio reconcile failed (best-effort, not raised)")
        return GlassesAudioReconcileResult(False, False, None, "error")
