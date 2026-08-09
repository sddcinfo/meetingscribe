"""Configuration for the hub adapters.

Values are plain dataclasses so the CLI can override any field and tests can
construct a config without touching the environment. No secrets, MACs, or PII
are baked in here: the MAC is resolved at runtime from the CLI flag, $INMO_MAC,
or the inmo driver default, exactly as the inmo CLI already does.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

# The meeting-scribe kiosk-loopback transcript stream. Read-only, local-only.
DEFAULT_VIEW_WS_URL = "ws://127.0.0.1:8444/api/ws/view"

# The PipeWire virtual source meeting-scribe captures from, and the sink we feed
# decoded PCM into. A pw-loopback couples them (sink -> source) so the graph
# presents one stable Audio/Source node named DEFAULT_MIC_SOURCE_NODE.
DEFAULT_MIC_SOURCE_NODE = "sovereignsight_go3_mic"
DEFAULT_MIC_SINK_NODE = "sovereignsight_go3_mic_in"

# The GO3 mic stream is 16 kHz mono per AudioHeader; ASR wants s16le at the same
# rate, so no resample is needed on the bridge (meeting-scribe resamples anyway).
GO3_SAMPLE_RATE = 16000
GO3_CHANNELS = 1

# meeting-scribe's TTS service (OpenAI-compatible /v1/audio/speech), a chart-pinned
# k3s ClusterIP. Its PCM response is 24 kHz mono; we resample down to GO3_SAMPLE_RATE
# before encoding. Opus is framed at 20 ms, matching the mic-side frame geometry.
K3S_TTS_URL = "http://10.96.0.22:8002"
GO3_TTS_SOURCE_SAMPLE_RATE = 24000
GO3_OPUS_FRAME_MS = 20


@dataclass
class MicBridgeConfig:
    """Glasses mic -> PipeWire virtual source -> meeting-scribe ASR."""

    mac: str | None = None
    pickup: str = "omni"  # omni (ELEVOC_NON_DIRECTIONAL) for rooms; directional for 1:1
    source_language: str = "en"
    target_language: str = "ja"
    mode: str = "simultaneous"  # simultaneous | dialogue
    mic_source_node: str = DEFAULT_MIC_SOURCE_NODE
    mic_sink_node: str = DEFAULT_MIC_SINK_NODE
    sample_rate: int = GO3_SAMPLE_RATE
    channels: int = GO3_CHANNELS
    ms_cli: str = "meeting-scribe"  # invoked for `audio route --mic-node ... --use-mic`
    route_meeting_scribe: bool = True
    # Optional tee of raw AudioData records (length-prefixed) for offline decode
    # validation with `sovereignsight decode`. Never committed (gitignored).
    capture_path: str | None = None
    dry_run: bool = False


@dataclass
class SpeakerBridgeConfig:
    """meeting-scribe TTS -> Opus encode -> ch5 AudioData -> glasses speaker.

    The mirror of :class:`MicBridgeConfig`. ``route`` picks the speaker target
    directly (``internal`` = glasses' own speaker, ``external`` = INMO Speaker /
    broadcast-other); ``direction`` ("self"/"other") is the higher-level intent
    and overrides ``route`` when set (self -> external, other -> internal).
    """

    mac: str | None = None
    route: str = "internal"  # internal (glasses speaker) | external (INMO Speaker/broadcast-other)
    direction: str | None = None  # self -> external, other -> internal; overrides route when set
    tts_url: str = K3S_TTS_URL
    voice: str = "studio"  # meeting-scribe studio voice name for the utterance
    language: str = "ja"  # language of the text being spoken (TTS-native)
    sample_rate: int = GO3_SAMPLE_RATE  # encoder + on-glasses playback rate
    tts_sample_rate: int = GO3_TTS_SOURCE_SAMPLE_RATE  # rate the TTS service returns
    channels: int = GO3_CHANNELS
    frame_ms: int = GO3_OPUS_FRAME_MS
    packets_per_message: int = 3  # Opus packets packed per AudioData (frameLength split)
    ms_per_char: int = 60  # utterance-length estimate for the half-duplex window
    request_timeout_s: float = 30.0
    dry_run: bool = False


# Workstream D (camera capture + screenshot + off-device image fetch + GB10 vision)
# ===========================================================================
#
# The GO3 exposes two RFCOMM/SPP services over the one Classic link (per the
# decompiled BluetoothMultiProfileHelper + SPPHighSpeedChannel):
#
#   * Control:    SDP UUID 0x2025, the driver's CONTROL_CHANNEL (ch5). Small
#                 protobuf control messages ride here (take-photo, screenshot
#                 trigger, media queries).
#   * High-speed: SDP UUID 0x2030 (SPPHighSpeedChannel.HIGH_SPEED_UUID). The
#                 bulk image/media transfer rides here so a multi-KB JPEG does
#                 not stall the control channel.
#
# The RFCOMM CHANNEL NUMBER for each UUID is resolved by SDP lookup at connect
# time, not a fixed constant (PROTOCOL.md open item 3). The plan brief's
# "0x7033/ch4" is a working label; the decompile shows the high-speed UUID as
# 0x2030. Which exact channel the bulk image arrives on is a HARDWARE-VALIDATION
# item (README section H): the image transfer may also arrive on the control
# channel (ch5) for smaller images, since both feed the same aa55 frame parser.
HIGH_SPEED_SDP_UUID = "00002030-0000-1000-8000-00805F9B34FB"
CONTROL_SDP_UUID = "00002025-0000-1000-8000-00805F9B34FB"

# Where fetched device images and screenshots are written by default. Both are
# gitignored; device media is never committed (PII).
DEFAULT_SCREENSHOT_DIR = "screenshots"
DEFAULT_MEDIA_DIR = "media"

# GB10 vision-language service (OpenAI-compatible /v1/chat/completions, a vLLM-
# served Qwen3-VL or equivalent). This is the INTENDED wiring, not a currently
# deployed meeting-scribe pin: the VL model must be brought up as its own k3s
# service (mirroring the ASR/TTS ClusterIP pins). Overridable via env so a live
# endpoint can be pointed at without a code change; the default is a neutral
# localhost placeholder so nothing dials a fabricated address.
GB10_VL_URL = os.environ.get("SOVEREIGNSIGHT_VL_URL", "http://127.0.0.1:8003")
GB10_VL_MODEL = os.environ.get("SOVEREIGNSIGHT_VL_MODEL", "qwen3-vl")


@dataclass
class ScreenshotConfig:
    """Companion-triggered screenshot: request -> receive -> reassemble -> save.

    The autonomous display-verification loop. ``request`` sends the control
    command that the iOS/Android console's screenshot button sends
    (ControlCommand SCREENSHOT); the glasses answer with an IMAGE message whose
    ImageData carries the framebuffer JPEG, which is reassembled and saved.
    """

    mac: str | None = None
    out_dir: str = DEFAULT_SCREENSHOT_DIR
    recv_timeout_s: float = 2.0
    # How long to wait for the whole image to arrive after the request is sent.
    receive_deadline_s: float = 15.0
    # Optionally describe the saved screenshot with the GB10 VL model.
    describe: bool = False
    vl_url: str = GB10_VL_URL
    vl_model: str = GB10_VL_MODEL
    dry_run: bool = False


@dataclass
class CameraConfig:
    """Photo capture + media enumeration over the control channel."""

    mac: str | None = None
    out_dir: str = DEFAULT_MEDIA_DIR
    recv_timeout_s: float = 2.0
    receive_deadline_s: float = 20.0
    # media http server toggle: the glasses expose fetched media over Wi-Fi HTTP
    # once opened; RFCOMM image transfer is the no-Wi-Fi path this hub uses.
    open_media_http_server: bool = False
    dry_run: bool = False


@dataclass
class VisionConfig:
    """GB10 VL describe/identify/photo-translate over an OpenAI-compatible API."""

    vl_url: str = GB10_VL_URL
    vl_model: str = GB10_VL_MODEL
    request_timeout_s: float = 60.0
    max_tokens: int = 512
    temperature: float = 0.0
    dry_run: bool = False


@dataclass
class DisplaySidecarConfig:
    """meeting-scribe transcript WS -> bounded queue -> serialized BT writer -> lens."""

    mac: str | None = None
    view_ws_url: str = DEFAULT_VIEW_WS_URL
    role: str = "phone"  # phone | glasses (which side of the bilingual line this is)
    source_language: str = "en"
    target_language: str = "ja"
    mode: str = "simultaneous"
    # A slow or hung BT write must never stall the WS reader, so the reader drops
    # the oldest queued line once this many are pending (drop-oldest backpressure).
    # Sized from a freshness SLO, not raised to thousands: a caption older than
    # ~30s is useless mid-conversation, so a giant queue would only hand the lens
    # hours of stale text (a 4096-deep queue at ~3s/write is literally hours). A
    # real meeting stays well under ~1 final line/s, so ceil(30s * peak rate) plus
    # margin lands at ~64: deep enough to ride out a transient BT stall, shallow
    # enough that anything the writer cannot reach inside the 30s window is shed.
    queue_maxsize: int = 64
    # Bound a single BT write so one wedged send cannot pin the writer task forever.
    write_timeout_s: float = 3.0
    # On connect the WS replays the meeting's journal. On the FIRST connect we
    # collapse that backlog to the single newest completed segment (no history is
    # wanted at bring-up); on a RECONNECT we forward every replayed line newer
    # than the last one already shown, so a WS flap does not silently drop the
    # lines between. Either way, an idle gap this long marks the replay done.
    catchup_idle_s: float = 0.4
    reconnect_backoff_s: float = 2.0
    # How many recent dedupe keys to remember (bounds memory over a long meeting).
    dedupe_history: int = 2048
    dry_run: bool = False
    # Live lens preview: periodically steal the writer's ch5 session for one
    # screenshot, OCR-check it against the last delivered line, and publish the
    # frame + verdict for the admin card. Off keeps the sidecar write-only.
    capture_enabled: bool = False
    capture_interval_s: float = 4.0
    # Max wait for the inline screenshot image on a capture (tiny frame).
    capture_deadline_s: float = 2.0
    # Immutable frame ring depth kept per meeting (bounds growth).
    lens_ring_size: int = 5
    # How often the coordinator rewrites health.json during silence, so a stable
    # meeting keeps advancing the record even when capture is off and no line is
    # delivered (the heartbeat that lets the UI tell idle from a stalled lens).
    heartbeat_interval_s: float = 5.0
    # Memory-backed runtime root the lens frames + verdict + health live under
    # (a systemd RuntimeDirectory tmpfs). Empty resolves from the unit env /
    # ``$XDG_RUNTIME_DIR`` (see ``lens_store.runtime_root``); the server routes
    # resolve the identical path.
    lens_runtime_root: str = ""
    # Hold the glasses A2DP transport open with a silent keepalive stream for the
    # duration of a lens-display meeting. Without it the sink suspends between TTS
    # utterances and the re-acquire raises a full-screen "Connected" banner that
    # covers the translation lens (see ``sink_keepalive``). On by default; the
    # dry-run / run_once path never builds it regardless.
    keepalive_enabled: bool = True
    # Bound on how long a queued lens send waits for the keepalive to confirm the
    # sink held. On expiry the writer sends anyway (a frozen lens is worse than a
    # possible banner). When the transport is held this is instant; kept short so
    # a degraded or wedged transport adds at most this per caption, never a stall.
    keepalive_ready_timeout_s: float = 1.5
    # GO3 physical button control (Phase 2): a GO-key / temple gesture drives an
    # atomic admin action (display-mode cycle, TTS toggle, brightness/volume) or a
    # sidecar-local lens freeze. Prod-only + meeting-scoped, a no-op on dev.
    buttons_enabled: bool = True
    # Idle wake cadence: how often the write loop polls the inbound ch5 stream for
    # a button press during SILENCE. A queued caption always preempts the poll.
    gesture_poll_interval_s: float = 0.2
    # Bound on the inbound recv per poll. Tiny: a press is a few small frames, and
    # a longer read would hold the writer lock away from captions.
    gesture_recv_timeout_s: float = 0.05
    # Glasses + ring battery telemetry: a periodic drain of the inbound ch5
    # stream independent of buttons_enabled and of the write loop's own idle
    # cadence, so a reading lands even with buttons off or a caption queue that
    # never idles. No CLI flag (config-only, like most knobs here).
    battery_enabled: bool = True
    battery_poll_interval_s: float = 10.0
    # Per-request timeout for the loopback admin client the sidecar uses both for
    # GO3 button actions (POST) and for pulling the admin-only slide notes (GET),
    # which drive the presentation teleprompter. Kept short: a wedged admin call
    # must never stall a gesture or a slide-note refresh. No CLI flag.
    server_control_timeout_s: float = 5.0
