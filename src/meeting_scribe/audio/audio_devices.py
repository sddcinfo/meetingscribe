"""PipeWire audio device IO + durable-identity resolution.

The lower layer under :mod:`meeting_scribe.audio.audio_routing`: live device
enumeration (``pw-dump`` + ``wpctl``), per-node volume get/set, the
catalog-supported-speakerphone detector, and the persisted
``(stable_id, discriminator)`` <-> live node-name resolution. ``audio_routing``
imports these for its settings + reconciliation logic (one-way: this module
never imports ``audio_routing``).

Pure parsing lives one layer further down in :mod:`audio_pw_parse`; the IO
functions here wrap pw-dump + wpctl in async ``run_in_executor``.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
from typing import Any

from meeting_scribe.audio.audio_pw_parse import (
    Ambiguous,
    NotFound,
    Resolved,
    ResolveResult,
    _discriminator_matches,
    parse_pw_dump_devices,
    parse_wpctl_defaults,
    parse_wpctl_volume,
)

logger = logging.getLogger(__name__)


def resolve_node_for_stable_id(
    stable_id: str,
    discriminator: dict[str, Any] | None,
    devices: list[dict[str, Any]],
) -> ResolveResult:
    """Find the current node name for a persisted ``(stable_id, discriminator)``.

    ``devices`` is a flat list of device entries (typically
    ``enumerate_audio_devices()["sources"]``). Returns a tagged union so
    callers can distinguish the three outcomes:

    * :class:`Resolved` - exactly one entry matched.
    * :class:`Ambiguous` - multiple entries shared the stable_id and the
      discriminator could not narrow to one. Carries the candidate list so
      the operator can disambiguate from the admin UI.
    * :class:`NotFound` - no entry matched (likely transient disconnect).

    An empty / falsy ``stable_id`` always returns :class:`NotFound` - the
    caller should not have invoked this with an empty identity.
    """
    if not stable_id:
        return NotFound()
    matches_by_stable: list[dict[str, Any]] = [
        d for d in devices if d.get("stable_id") == stable_id
    ]
    if not matches_by_stable:
        return NotFound()
    if len(matches_by_stable) == 1:
        return Resolved(node_name=matches_by_stable[0]["node_name"])
    # Multiple stable_id matches - try to disambiguate by discriminator.
    narrowed = [
        d
        for d in matches_by_stable
        if _discriminator_matches(discriminator, d.get("discriminator"))
    ]
    if len(narrowed) == 1:
        return Resolved(node_name=narrowed[0]["node_name"])
    # Fail closed - surface candidates so the operator can pick one.
    return Ambiguous(
        candidates=[
            {"node_name": d["node_name"], "discriminator": d.get("discriminator") or {}}
            for d in matches_by_stable
        ]
    )


async def _run(argv: list[str], *, timeout: float = 5.0) -> subprocess.CompletedProcess:
    loop = asyncio.get_running_loop()

    def _blocking() -> subprocess.CompletedProcess:
        try:
            return subprocess.run(  # noqa: S603
                argv,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
        except FileNotFoundError:
            # Hosts without PipeWire (a non-appliance LAN server) have no
            # pw-dump/wpctl at all; an empty device list is the truthful
            # answer there, a 500 just wedges the routing UI.
            return subprocess.CompletedProcess(argv, returncode=127, stdout="", stderr="not found")

    return await loop.run_in_executor(None, _blocking)


async def fetch_device_volume(node_ref: int | str) -> dict[str, Any] | None:
    """``wpctl get-volume <node_ref>`` → parsed dict, or ``None`` on failure.

    ``node_ref`` may be the numeric node id (preferred - stable for the
    lifetime of the PipeWire session) or a wpctl alias like
    ``@DEFAULT_AUDIO_SINK@``.
    """
    proc = await _run(["wpctl", "get-volume", str(node_ref)], timeout=2.0)
    if proc.returncode != 0:
        return None
    return parse_wpctl_volume(proc.stdout)


async def set_device_volume(
    node_ref: int | str,
    *,
    volume: float | None = None,
    muted: bool | None = None,
) -> bool:
    """Apply a volume and/or mute change. Returns False if any wpctl call failed.

    ``volume`` is in linear 0.0-1.5 range (1.0 = 100%, anything above 1.0
    is amplification). The wpctl default ceiling is 1.5 - caller is
    expected to validate the range.
    """
    ok = True
    if volume is not None:
        proc = await _run(["wpctl", "set-volume", str(node_ref), f"{volume:.2f}"], timeout=2.0)
        if proc.returncode != 0:
            logger.warning(
                "wpctl set-volume %s %.2f failed: %s",
                node_ref,
                volume,
                (proc.stderr or proc.stdout).strip(),
            )
            ok = False
    if muted is not None:
        proc = await _run(
            ["wpctl", "set-mute", str(node_ref), "1" if muted else "0"],
            timeout=2.0,
        )
        if proc.returncode != 0:
            logger.warning(
                "wpctl set-mute %s %s failed: %s",
                node_ref,
                muted,
                (proc.stderr or proc.stdout).strip(),
            )
            ok = False
    return ok


async def enumerate_audio_devices() -> dict[str, list[dict[str, Any]]]:
    """Live ``pw-dump``-driven enumeration of audio sinks + sources.

    Augments each entry with ``is_default: bool`` from
    ``wpctl status`` and ``volume: float`` + ``muted: bool`` from
    ``wpctl get-volume``. Returns ``{"sources": [...], "sinks": [...]}``.
    """
    dump_proc, status_proc = await asyncio.gather(
        _run(["pw-dump"]),
        _run(["wpctl", "status"]),
    )
    devices = parse_pw_dump_devices(dump_proc.stdout if dump_proc.returncode == 0 else "")
    defaults = parse_wpctl_defaults(status_proc.stdout) if status_proc.returncode == 0 else {}
    for src in devices["sources"]:
        src["is_default"] = src.get("node_id") == defaults.get("source")
    for sink in devices["sinks"]:
        sink["is_default"] = sink.get("node_id") == defaults.get("sink")

    all_entries = devices["sources"] + devices["sinks"]
    if all_entries:
        volumes = await asyncio.gather(
            *(fetch_device_volume(e["node_id"]) for e in all_entries),
            return_exceptions=True,
        )
        for entry, vol in zip(all_entries, volumes):
            if isinstance(vol, dict):
                entry["volume"] = vol["volume"]
                entry["muted"] = vol["muted"]
            else:
                entry["volume"] = None
                entry["muted"] = None
    return devices


# Model tokens of the CATALOG-supported speakerphones. This is an allowlist, not
# a generic "looks like a speakerphone" heuristic: only a device meeting-scribe
# fully supports (catalog entry + udev rule + daemon source/wideband branches +
# WirePlumber pin) may be auto-promoted to the meeting mic / room sink, so an
# unsupported speakerphone (an SP3022, a Poly, any other brand) is never seeded.
# The PipeWire ALSA node name embeds the USB product string verbatim
# (``...Dell_SP325_Speakerphone...``), which is the same signal the WirePlumber
# pin matches on. Keep this in lockstep with ``speakerphone.catalog.CATALOG``:
# add ``"sl525"`` here only when the SL525 is added there (and to udev + the
# daemon branches + a pin). "sp325" is not a substring of "sp3022", so the older
# device is correctly excluded.
_SPEAKERPHONE_KEYWORDS: tuple[str, ...] = ("sp325",)


def _looks_like_speakerphone(entry: dict[str, Any]) -> bool:
    """True only for a USB device whose node name / description names a
    CATALOG-supported speakerphone (currently the Dell SP325). Not a generic
    speakerphone heuristic - see :data:`_SPEAKERPHONE_KEYWORDS`."""
    if entry.get("device_class") != "usb":
        return False
    haystack = f"{entry.get('node_name', '')} {entry.get('description', '')}".lower()
    return any(kw in haystack for kw in _SPEAKERPHONE_KEYWORDS)


# NOTE: ``derive_stable_identity_for_node`` deliberately lives in
# ``audio_routing`` (not here): it calls ``enumerate_audio_devices`` internally,
# and the reconciliation tests patch ``audio_routing.enumerate_audio_devices`` -
# keeping derive there means its bare-name call resolves to the patchable
# ``audio_routing`` global rather than this module's binding.
