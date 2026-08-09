"""Pure PipeWire/wpctl parsing + node-resolution types (extracted from audio_routing.py).

No subprocess / settings I/O / patched globals - parses text into structured data,
classifies devices, and holds the ResolveResult hierarchy. audio_routing re-exports these.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Literal

logger = logging.getLogger("meeting_scribe.audio.audio_routing")


_DeviceKind = Literal["source", "sink"]


def _classify_device(node_name: str, device_api: str | None) -> str:
    """Return a coarse label the UI groups by: ``"usb"`` / ``"bluetooth"``
    / ``"hdmi"`` / ``"alsa"``.

    Pure heuristic on the node name + ``device.api`` PipeWire prop -
    sufficient for grouping devices in a dropdown, never used for
    routing decisions.
    """
    if (device_api or "").lower() == "bluez5":
        return "bluetooth"
    name = (node_name or "").lower()
    if "usb-" in name:
        return "usb"
    if "hdmi" in name or "displayport" in name:
        return "hdmi"
    return "alsa"


def _parse_pw_dump_arrays(pw_dump_text: str) -> list[dict[str, Any]]:
    """Parse pw-dump output, tolerant of multiple concatenated JSON arrays.

    pw-dump (even without ``-m``) sometimes emits two snapshots in a
    single stdout when PipeWire activity races the dump call - e.g. a
    parallel ``wpctl status`` triggers a Client added/removed event
    that pw-dump rolls into a second array before exiting. The
    standard ``json.loads`` rejects this with "Extra data". We use
    :class:`json.JSONDecoder.raw_decode` in a loop so every snapshot
    is parsed; later snapshots win on node id collisions, so the
    returned list reflects the freshest state.
    """
    decoder = json.JSONDecoder()
    text = pw_dump_text.lstrip()
    merged: dict[Any, dict[str, Any]] = {}
    while text:
        try:
            chunk, idx = decoder.raw_decode(text)
        except json.JSONDecodeError as exc:
            logger.warning("pw-dump JSON parse failed: %s", exc)
            break
        if isinstance(chunk, list):
            for item in chunk:
                if isinstance(item, dict):
                    merged[item.get("id")] = item
        elif isinstance(chunk, dict):
            merged[chunk.get("id")] = chunk
        text = text[idx:].lstrip()
    return list(merged.values())


def parse_pw_dump_devices(pw_dump_text: str) -> dict[str, list[dict[str, Any]]]:
    """Walk pw-dump output and return ``{"sources": [...], "sinks": [...]}``.

    Each entry: ``{"node_id", "node_name", "description", "kind",
    "device_class"}``. ``description`` falls back to ``node_name`` when
    the device didn't supply one. Pure function so the test suite can
    drive it from a fixture without spawning pw-dump.

    Tolerant of multiple concatenated JSON arrays - see
    :func:`_parse_pw_dump_arrays`.
    """
    data = _parse_pw_dump_arrays(pw_dump_text)
    sources: list[dict[str, Any]] = []
    sinks: list[dict[str, Any]] = []
    for obj in data:
        if not isinstance(obj, dict):
            continue
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        info = obj.get("info") or {}
        props = info.get("props") or {}
        media_class = props.get("media.class")
        if media_class not in ("Audio/Source", "Audio/Sink"):
            continue
        node_name = props.get("node.name") or ""
        if not node_name:
            continue
        kind: _DeviceKind = "source" if media_class == "Audio/Source" else "sink"
        # Discriminator narrows a stable_id when one physical device exposes
        # multiple sources or profiles (composite USB cards, hubs with two
        # identical headsets, etc.). Pulled straight from pw-dump props so
        # the test suite can drive it from fixtures without device hardware.
        channels = props.get("audio.channels") or props.get("audio.channelmap")
        try:
            channels_int = int(channels) if channels is not None else None
        except TypeError, ValueError:
            channels_int = None
        discriminator = {
            "port": (
                props.get("device.profile.name")
                or props.get("api.alsa.pcm.stream")
                or props.get("port.name")
                or ""
            ),
            "nick": props.get("node.nick") or "",
            "channels": channels_int,
            "direction": kind,
        }
        entry = {
            "node_id": obj.get("id"),
            "node_name": node_name,
            "description": props.get("node.description") or node_name,
            "kind": kind,
            "device_class": _classify_device(node_name, props.get("device.api")),
            "stable_id": _physical_audio_device_id(node_name),
            "discriminator": discriminator,
        }
        if kind == "source":
            sources.append(entry)
        else:
            sinks.append(entry)
    sources.sort(key=lambda e: (e["device_class"], e["description"].lower()))
    sinks.sort(key=lambda e: (e["device_class"], e["description"].lower()))
    return {"sources": sources, "sinks": sinks}


# wpctl status decorates each row with box-drawing chars (``│``,
# ``├─``) that aren't ``\s``, so we can't anchor the regex at the
# start. Match the asterisk + id + name anywhere on the line.
_DEFAULT_RE = re.compile(r"\*\s+(\d+)\.\s+(.+?)\s+\[")


def parse_wpctl_defaults(wpctl_status_text: str) -> dict[str, int | None]:
    """Extract default sink + source ids from ``wpctl status`` output.

    The default markers are the ``*`` rows under the ``Sinks:`` and
    ``Sources:`` sections. Returns ``{"source": id_or_None,
    "sink": id_or_None}``.
    """
    section: str | None = None
    out: dict[str, int | None] = {"source": None, "sink": None}
    for raw in wpctl_status_text.splitlines():
        line = raw.rstrip()
        # Section headers look like ``├─ Sinks:`` / ``├─ Sources:``.
        if line.endswith("Sinks:"):
            section = "sink"
            continue
        if line.endswith("Sources:"):
            section = "source"
            continue
        if line.endswith("Sink endpoints:") or line.endswith("Source endpoints:"):
            section = None
            continue
        if section is None:
            continue
        m = _DEFAULT_RE.search(line)
        if m and out.get(section) is None:
            try:
                out[section] = int(m.group(1))
            except ValueError:
                pass  # pw-metadata default-node id non-numeric - leave section unset for caller
    return out


def _physical_audio_device_id(node_name: str | None) -> str:
    """Return a stable physical-device key for a PipeWire audio node.

    PipeWire exposes input and output nodes with different prefixes and
    profile suffixes. For room TTS we need to know whether a selected speaker
    and mic are the same piece of hardware, e.g. the SP325 USB sink/source.
    Empty string means "unknown", and callers should treat unknown as unsafe.
    """
    name = (node_name or "").strip()
    if not name:
        return ""
    bluez = re.match(r"^bluez_(?:input|output)\.([A-Fa-f0-9_:-]+)", name)
    if bluez:
        return f"bluez:{bluez.group(1).replace('_', ':').lower()}"
    usb = re.match(r"^alsa_(?:input|output)\.usb-(.+?)-\d{2}\.", name)
    if usb:
        return f"usb:{usb.group(1).lower()}"
    pci = re.match(r"^alsa_(?:input|output)\.pci-(.+?)\.", name)
    if pci:
        return f"pci:{pci.group(1).lower()}"
    # Last-resort normalization for synthetic test nodes or unusual ALSA
    # names. Keep this conservative so unrelated devices do not match.
    generic = re.sub(r"^alsa_(?:input|output)\.", "", name)
    generic = re.sub(r"\.(?:analog|iec958|hdmi|mono|stereo|surround).*$", "", generic)
    return generic.lower() if generic and generic != name else ""


def audio_nodes_share_physical_device(source_node: str | None, sink_node: str | None) -> bool:
    """True when source + sink appear to be two endpoints of one device."""
    source_id = _physical_audio_device_id(source_node)
    sink_id = _physical_audio_device_id(sink_node)
    return bool(source_id and sink_id and source_id == sink_id)


# ── stable_id resolution (tagged union) ────────────────────────
#
# Persisted mic bindings drift on USB reconnect because wireplumber appends
# a per-instance ``.N`` counter to the node name. The resolver below maps
# a persisted ``(stable_id, discriminator)`` pair back to whatever node
# name the device is currently exposing. It fails closed on ambiguity:
# if the stable_id matches multiple present sources and the discriminator
# can't narrow to exactly one, we return ``Ambiguous(candidates=…)`` and
# the operator gets a banner to pick one.


class ResolveResult:
    """Tagged union returned by :func:`resolve_node_for_stable_id`."""

    kind: str = "abstract"


class Resolved(ResolveResult):
    kind = "resolved"

    def __init__(self, node_name: str) -> None:
        self.node_name = node_name


class Ambiguous(ResolveResult):
    kind = "ambiguous"

    def __init__(self, candidates: list[dict[str, Any]]) -> None:
        self.candidates = candidates


class NotFound(ResolveResult):
    kind = "not_found"


def _discriminator_matches(want: dict[str, Any] | None, have: dict[str, Any] | None) -> bool:
    """Compare a persisted discriminator against a live one.

    Empty / ``None`` ``want`` means the persisted binding was legacy
    (no discriminator), so any live entry matches. ``have`` should be the
    discriminator dict the enumeration step put on the device entry.
    Field-by-field equality on non-empty ``want`` fields only: a field
    that's missing on ``want`` doesn't constrain.
    """
    if not want:
        return True
    have = have or {}
    for key, expected in want.items():
        if expected in (None, ""):
            continue
        actual = have.get(key)
        if actual != expected:
            return False
    return True


def admin_room_sinks_collide(
    *,
    admin_sink: str | None,
    room_sink: str | None,
    admin_lang: str | None,
    room_lang: str | None,
) -> bool:
    """True when admin TTS and room TTS would render the same language to
    the same physical speaker, producing the dual-render echo we hit
    when both routes were pointed at the same speakerphone.

    The collision rule: admin and room sinks share a physical PipeWire
    device AND room TTS would also emit the admin's target language -
    either room is "all" (every translated language) or room equals
    admin. Different room/admin language picks on a shared speaker are
    intentional bilingual output, not a bug.
    """
    if not admin_sink or not room_sink:
        return False
    if not audio_nodes_share_physical_device(admin_sink, room_sink):
        return False
    admin_lang = (admin_lang or "").strip().lower() or "en"
    room_lang = (room_lang or "").strip().lower() or "all"
    return room_lang == "all" or room_lang == admin_lang


_VOLUME_RE = re.compile(r"Volume:\s*([0-9]+(?:\.[0-9]+)?)")


def parse_wpctl_volume(text: str) -> dict[str, Any] | None:
    """Parse ``wpctl get-volume`` output into ``{"volume": float, "muted": bool}``.

    Sample inputs::

        "Volume: 0.85\\n"
        "Volume: 1.00 [MUTED]\\n"

    Returns ``None`` when the line doesn't match (wpctl prints an error
    to stderr and a non-Volume line to stdout when the node id is
    unknown - better to drop the entry than guess a level).
    """
    if not text:
        return None
    m = _VOLUME_RE.search(text)
    if not m:
        return None
    try:
        volume = float(m.group(1))
    except ValueError:
        return None
    muted = "[MUTED]" in text
    return {"volume": volume, "muted": muted}
