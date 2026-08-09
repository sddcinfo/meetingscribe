"""Server-side audio-out client that plays TTS bytes through the local
PipeWire default sink.

Registered into ``state._audio_out_clients`` at server lifespan when
:func:`should_enable_local_sink` returns True. The fan-out in
:mod:`meeting_scribe.audio.output_pipeline` treats this listener like
any other audio-out consumer: same ``preferred_language`` /
``voice_mode`` / ``interpretation_mode`` filtering, same ``wav-pcm``
byte stream as a guest WebSocket would receive.

Implementation: a long-lived ``pw-cat --playback`` subprocess receives
raw PCM written to its stdin. Each incoming WAV frame is parsed via
:mod:`wave`, the RIFF header is stripped, and the PCM payload is
forwarded. On a broken pipe or process death we transparently respawn
on the next delivery - the subprocess is best-effort and a single
crashed pw-cat must not stall the fan-out.

The module is intentionally independent of the (still-unimplemented)
:mod:`meeting_scribe.audio.bt_bridge` state machine. A BT headset is
just one possible default sink; if the operator's BT device is paired
+ in HFP profile, the system default sink resolves to the BT speaker
node and TTS plays through it. ALSA / HDMI sinks are handled by the
same code path with no special-casing.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import subprocess
import time
import wave

from meeting_scribe.audio.audio_routing import (
    SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE,
    SETTINGS_AUDIO_GLASSES_TTS_SINK_NODE,
    SETTINGS_AUDIO_MEETING_MIC_ACTIVE,
    SETTINGS_AUDIO_MEETING_MIC_NODE,
    SETTINGS_AUDIO_ROOM_TTS_SINK_NODE,
    audio_nodes_share_physical_device,
)
from meeting_scribe.runtime import state
from meeting_scribe.server_support.sessions import ClientSession
from meeting_scribe.server_support.settings_store import (
    _effective_glasses_tts_enabled,
    _effective_interpretation_enabled,
    _effective_tts_voice_mode,
    _load_settings_override,
)

logger = logging.getLogger(__name__)


# TTS output is 24 kHz mono int16 - see
# ``output_pipeline._send_audio_to_listeners`` (source_rate=24000) and
# ``_build_riff_wav`` (16-bit PCM mono). Any mismatch with the WAV
# header would be caught in :func:`_strip_wav_header` and skipped.
LOCAL_SINK_PCM_RATE = 24000
LOCAL_SINK_PCM_CHANNELS = 1
LOCAL_SINK_PCM_SAMPWIDTH = 2
LOCAL_SINK_WRITE_TIMEOUT_S = float(os.environ.get("SCRIBE_LOCAL_SINK_WRITE_TIMEOUT_S", "2.5"))
LOCAL_SINK_QUEUE_MAXSIZE = int(os.environ.get("SCRIBE_LOCAL_SINK_QUEUE_MAXSIZE", "64"))
# How recently a track must have written PCM to its sink to read as
# "playing" in the admin TTS-output status. Longer than a single TTS
# buffer so the indicator does not strobe between back-to-back segments,
# short enough that it drops within a couple of seconds of the last word.
LOCAL_SINK_PLAYING_WINDOW_S = 2.0

# Settings keys - operator-tunable from the admin UI's Audio routing
# card. ``SETTINGS_LOCAL_SINK_TARGET`` is the legacy alias retained so
# pre-routing-UI deployments don't lose their pinned sink on upgrade.
SETTINGS_LOCAL_SINK_LANGUAGE = "local_sink_language"
SETTINGS_ADMIN_TTS_LANGUAGE = "admin_tts_language"
SETTINGS_ROOM_TTS_LANGUAGE = "room_tts_language"
SETTINGS_LOCAL_SINK_MODE = "local_sink_mode"
SETTINGS_LOCAL_SINK_TARGET = "local_sink_target_node"
# Explicit operator opt-in for local TTS playback. Pre-PR1.I, TTS
# auto-engaged whenever ANY sink was configured - making it
# impossible to set ``audio_room_tts_sink_node`` for room mic capture
# without also getting unsolicited TTS playback. Now: TTS is OFF by
# default; operator must POST true to /api/admin/audio/tts/enabled
# (or run ``meeting-scribe audio tts enable``) to opt in. The
# settings_store migration sets this to True on first read for
# existing installs that already had a sink configured, so behavior
# is preserved on upgrade.
SETTINGS_TTS_ENABLED = "tts_enabled"
LOCAL_SINK_ROLE_ADMIN = "admin_tts"
LOCAL_SINK_ROLE_ROOM = "room_tts"
LOCAL_SINK_ROLE_GLASSES = "glasses_tts"
# Glasses A2DP output is gated independently of ``tts_enabled`` (which
# only covers the admin/room roles) - a separate opt-in toggle + target
# language, since the glasses are a distinct physical device an operator
# may want playing TTS even while the room/admin sinks are off.
SETTINGS_GLASSES_TTS_ENABLED = "glasses_tts_enabled"
SETTINGS_GLASSES_TTS_LANGUAGE = "glasses_tts_language"
# Master TTS kill switch (Phase 4). Sits ABOVE the per-track enables and
# the legacy ``tts_enabled``: when False, every output track is
# suppressed, including browser listeners (via ``_listener_tts_demand``)
# and every local sink (admin, room, glasses). Default True so flipping
# the master is a deliberate "stop all TTS now" action, not a fresh-
# install gate.
SETTINGS_TTS_MASTER_ENABLED = "tts_master_enabled"
# Independent per-track enables (Phase 4). Admin/room fall back to the
# legacy ``tts_enabled`` when their own key is absent so an upgrade that
# opted in via ``tts_enabled`` keeps both tracks live without re-toggling.
# Glasses already had its own ``glasses_tts_enabled`` opt-in (default off).
SETTINGS_ADMIN_TTS_ENABLED = "admin_tts_enabled"
SETTINGS_ROOM_TTS_ENABLED = "room_tts_enabled"

# Per-track enable settings key by local-sink role. Admin/room have a
# legacy fallback (see ``_track_own_enabled``); glasses reuses its own
# pre-existing opt-in key.
_TRACK_ENABLE_KEY: dict[str, str] = {
    LOCAL_SINK_ROLE_ADMIN: SETTINGS_ADMIN_TTS_ENABLED,
    LOCAL_SINK_ROLE_ROOM: SETTINGS_ROOM_TTS_ENABLED,
    LOCAL_SINK_ROLE_GLASSES: SETTINGS_GLASSES_TTS_ENABLED,
}


def _master_tts_enabled(settings: dict) -> bool:
    """Master TTS gate, defaulting to on. See ``SETTINGS_TTS_MASTER_ENABLED``."""
    value = settings.get(SETTINGS_TTS_MASTER_ENABLED, True)
    return value if isinstance(value, bool) else True


def _track_own_enabled(settings: dict, role: str) -> bool:
    """The track's OWN persisted enable, without the master gate applied.

    This is the value the per-track UI toggle reflects. Admin and room
    fall back to the legacy ``tts_enabled`` flag when their per-track key
    has never been written (upgrade-compatible); glasses defaults off.
    """
    key = _TRACK_ENABLE_KEY.get(role)
    if key is not None and key in settings:
        return bool(settings.get(key))
    if role in (LOCAL_SINK_ROLE_ADMIN, LOCAL_SINK_ROLE_ROOM):
        return bool(settings.get(SETTINGS_TTS_ENABLED, False))
    return False


def _track_enabled(settings: dict, role: str) -> bool:
    """Effective per-track enable: master gate AND the track's own flag."""
    return _master_tts_enabled(settings) and _track_own_enabled(settings, role)


def _resolve_sink_language(
    settings: dict,
    key: str,
    *,
    default: str = "en",
    allow_all: bool = False,
) -> str:
    """Return the target language for server-side room/headset TTS.

    Empty ``preferred_language`` means "synthesize every translated language".
    That is useful for a browser monitor, but not for a single physical room
    sink: in bidirectional interpretation it doubles TTS load and can play the
    source speaker's language back into the room. Keep the configured target
    language active even while consecutive interpretation buffering is enabled.
    Operators can still opt into all languages with ``all`` when debugging.
    """
    value = str(settings.get(key, default) or default).strip().lower()
    if value in {"all", "*", "any"}:
        if not allow_all:
            return default
        return ""
    return value or default


def resolve_local_sink_language(settings: dict) -> str:
    """Legacy/admin physical TTS target language."""
    return _resolve_sink_language(
        settings,
        SETTINGS_ADMIN_TTS_LANGUAGE
        if SETTINGS_ADMIN_TTS_LANGUAGE in settings
        else SETTINGS_LOCAL_SINK_LANGUAGE,
        default="en",
        allow_all=False,
    )


def resolve_room_sink_language(settings: dict) -> str:
    """In-room physical TTS target language; empty means all directions."""
    return _resolve_sink_language(
        settings, SETTINGS_ROOM_TTS_LANGUAGE, default="all", allow_all=True
    )


def resolve_glasses_sink_language(settings: dict) -> str:
    """Glasses A2DP TTS target language. Single language only, no "all"
    sentinel: the glasses speaker is one listener, not a room full of them."""
    return _resolve_sink_language(
        settings, SETTINGS_GLASSES_TTS_LANGUAGE, default="en", allow_all=False
    )


def _resolve_sink_target(settings: dict, role: str = LOCAL_SINK_ROLE_ADMIN) -> str | None:
    """Pick the configured PipeWire sink node name from settings.

    Priority: the new audio-routing key (set by the admin UI) wins over
    the legacy ``local_sink_target_node`` key. Empty string → None
    (PipeWire default sink).
    """
    if role == LOCAL_SINK_ROLE_GLASSES:
        return settings.get(SETTINGS_AUDIO_GLASSES_TTS_SINK_NODE, "") or ""
    if role == LOCAL_SINK_ROLE_ROOM:
        target = settings.get(SETTINGS_AUDIO_ROOM_TTS_SINK_NODE)
    else:
        target = settings.get(SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE)
        if not target:
            target = settings.get(SETTINGS_LOCAL_SINK_TARGET)
    return target or None


def _strip_wav_header(data: bytes) -> bytes | None:
    """Return the PCM payload of a 16-bit mono RIFF WAV, or None.

    The fan-out always emits 16-bit mono PCM (see
    ``output_pipeline._build_riff_wav``); anything else is unexpected
    and dropped rather than fed garbage to pw-cat.
    """
    if not data.startswith(b"RIFF"):
        return None
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            if wf.getsampwidth() != LOCAL_SINK_PCM_SAMPWIDTH:
                return None
            if wf.getnchannels() != LOCAL_SINK_PCM_CHANNELS:
                return None
            return wf.readframes(wf.getnframes())
    except wave.Error, EOFError:
        return None


class LocalSinkListener:
    """Plays the audio fan-out's wav-pcm bytes through the local PipeWire sink.

    Implements the :class:`AudioListener` Protocol implicitly via
    :meth:`send_bytes` + :meth:`__hash__`. Holds a long-lived
    ``pw-cat --playback`` subprocess fed raw PCM. The serialization
    lock prevents two concurrent fan-out deliveries from interleaving
    PCM into the same stdin.
    """

    def __init__(
        self,
        *,
        target_node: str | None = None,
        role: str = LOCAL_SINK_ROLE_ADMIN,
        echo_guard: bool = False,
    ) -> None:
        self.audio_format = "wav-pcm"
        self.role = role
        self.echo_guard = echo_guard
        self.deliveries = 0
        # Monotonic timestamp of the last PCM write that reached this
        # sink. The admin TTS-output status derives the per-track
        # "playing" indicator from it (see LOCAL_SINK_PLAYING_WINDOW_S);
        # 0.0 means nothing has ever played through this listener.
        self.last_delivery_at = 0.0
        self.respawn_count = 0
        self.playback_until = 0.0
        self.last_played_target_lang: str | None = None
        self.last_played_text = ""
        self._target_node = target_node or None
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = asyncio.Lock()
        self._queue: asyncio.Queue[tuple[bytes, float]] | None = None
        self._writer_task: asyncio.Task[None] | None = None
        self._queued_playback_until = 0.0
        self.dropped_buffers = 0

    def __hash__(self) -> int:
        return id(self)

    @property
    def cookies(self) -> dict[str, str]:
        return {}

    async def send_bytes(self, data: bytes) -> None:
        pcm = _strip_wav_header(data)
        if pcm is None:
            return
        duration_s = len(pcm) / (
            LOCAL_SINK_PCM_RATE * LOCAL_SINK_PCM_CHANNELS * LOCAL_SINK_PCM_SAMPWIDTH
        )
        now = asyncio.get_running_loop().time()
        self._queued_playback_until = max(self._queued_playback_until, now) + duration_s
        if self.echo_guard:
            state.local_tts_playback_until = max(
                getattr(state, "local_tts_playback_until", 0.0),
                self._queued_playback_until + 0.75,
            )
        queue = self._ensure_queue()
        try:
            queue.put_nowait((pcm, duration_s))
        except asyncio.QueueFull:
            self.dropped_buffers += 1
            logger.warning(
                "local-sink playback queue full; dropping newest TTS buffer "
                "queue_size=%d queue_max=%d dropped=%d",
                queue.qsize(),
                LOCAL_SINK_QUEUE_MAXSIZE,
                self.dropped_buffers,
            )
        self._ensure_writer_task()

    def _ensure_queue(self) -> asyncio.Queue[tuple[bytes, float]]:
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=LOCAL_SINK_QUEUE_MAXSIZE)
        return self._queue

    def _ensure_writer_task(self) -> None:
        task = self._writer_task
        if task is None or task.done():
            self._writer_task = asyncio.create_task(self._writer_loop(), name="local-sink-writer")

    async def _writer_loop(self) -> None:
        queue = self._ensure_queue()
        while True:
            pcm, duration_s = await queue.get()
            try:
                async with self._lock:
                    timeout_s = max(LOCAL_SINK_WRITE_TIMEOUT_S, duration_s + 1.0)
                    try:
                        await asyncio.wait_for(
                            asyncio.to_thread(self._write_pcm_sync, pcm),
                            timeout=timeout_s,
                        )
                        self.deliveries += 1
                        # Monotonic clock (not loop time) so the admin
                        # status handler can compare against
                        # time.monotonic() without sharing this loop.
                        self.last_delivery_at = time.monotonic()
                    except TimeoutError:
                        logger.warning(
                            "local-sink pw-cat write timed out after %.1fs; respawning",
                            timeout_s,
                        )
                        self.respawn_count += 1
                        self._kill_proc()
                    except (BrokenPipeError, OSError) as e:
                        logger.info("local-sink pw-cat dead, respawning: %r", e)
                        self.respawn_count += 1
                        self._kill_proc()
            finally:
                queue.task_done()

    def _write_pcm_sync(self, pcm: bytes) -> None:
        proc = self._ensure_proc()
        if proc is None or proc.stdin is None:
            return
        proc.stdin.write(pcm)
        proc.stdin.flush()

    def _ensure_proc(self) -> subprocess.Popen[bytes] | None:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        argv = [
            "pw-cat",
            "--playback",
            f"--rate={LOCAL_SINK_PCM_RATE}",
            f"--channels={LOCAL_SINK_PCM_CHANNELS}",
            "--format=s16",
        ]
        if self._target_node:
            argv += ["--target", self._target_node]
        argv += ["-"]
        try:
            self._proc = subprocess.Popen(  # noqa: S603
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError as e:
            logger.warning("pw-cat unavailable: %r", e)
            self._proc = None
            return None
        return self._proc

    def _kill_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            proc.kill()
        except Exception:
            pass  # pw-cat already exited - nothing left to signal

    def retarget(self, target_node: str | None) -> None:
        """Update the target sink node + kill any live pw-cat.

        Next ``send_bytes`` respawns pw-cat against the new node - no
        listener re-registration in the fan-out, no race against TTS
        deliveries that arrive mid-switch (those go to the old node
        and the broken-pipe path catches up). Idempotent on repeated
        calls with the same target.
        """
        new_target = target_node or None
        if new_target == self._target_node and self._proc is not None:
            return
        self._target_node = new_target
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass  # pw-cat stdin already closed - next send_bytes will respawn on the new target

    async def drain(self) -> None:
        """Wait for queued local playback writes; used by focused tests."""
        if self._queue is not None:
            await self._queue.join()

    def shutdown(self) -> None:
        task = self._writer_task
        self._writer_task = None
        if task is not None:
            task.cancel()
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass  # pw-cat already gone - proceed to the wait/terminate fallback below
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
                proc.wait(timeout=1)
            except OSError, subprocess.TimeoutExpired:
                pass  # shutdown is best-effort; OS will reap pw-cat when this process exits


def should_enable_local_sink() -> bool:
    """Enable when the master gate is on AND at least one of the admin /
    room tracks is both per-track-enabled and has a usable sink configured.

    Pre-PR1.I, presence-of-sink alone gated TTS - making it impossible
    to set ``audio_room_tts_sink_node`` for room mic capture without
    also getting unsolicited TTS playback. PR1.I split that with
    ``tts_enabled``; Phase 4 splits it further into a master kill switch
    plus independent admin / room enables (``_track_enabled``). The
    glasses track keeps its own gate in ``should_enable_glasses_sink``.

    Never fall back to PipeWire's default sink here: on a meeting-room box the
    default may be the room speakerphone, so a browser/laptop mic can hear its own
    TTS output. Admin TTS must target an explicitly chosen private/headphone
    sink; in-room TTS must target an explicitly chosen room sink.
    """
    settings = _load_settings_override()
    if not _master_tts_enabled(settings):
        return False
    if _track_enabled(settings, LOCAL_SINK_ROLE_ADMIN) and _resolve_sink_target(
        settings, LOCAL_SINK_ROLE_ADMIN
    ):
        return True
    return bool(
        _track_enabled(settings, LOCAL_SINK_ROLE_ROOM) and _resolve_safe_room_sink_target(settings)
    )


def _resolve_safe_room_sink_target(settings: dict) -> str | None:
    target = _resolve_sink_target(settings, LOCAL_SINK_ROLE_ROOM)
    if not target:
        return None
    mic_node = str(settings.get(SETTINGS_AUDIO_MEETING_MIC_NODE) or "").strip()
    mic_active = bool(settings.get(SETTINGS_AUDIO_MEETING_MIC_ACTIVE, False))
    if mic_active and audio_nodes_share_physical_device(mic_node, target):
        return target
    logger.warning(
        "room TTS sink ignored until matching server mic is active: mic_active=%s mic=%s sink=%s",
        mic_active,
        mic_node or "<none>",
        target,
    )
    return None


def should_enable_glasses_sink() -> bool:
    """Enable glasses TTS when the operator opted in AND a sink node is set.

    Deliberately independent of ``should_enable_local_sink()``: the
    glasses are a separate physical A2DP output, not the room speaker
    or the admin headphone jack, so their toggle and language are their
    own settings. Unlike the room role, no mic-collocation check applies
    here - ``_resolve_safe_room_sink_target``'s same-physical-device
    requirement exists to keep room TTS from feeding back into the room
    mic, and the glasses speaker is a different device entirely.

    The Phase-4 master gate still applies on top: with the master off,
    the glasses track is suppressed like every other track so the kill
    switch is truly global.
    """
    settings = _load_settings_override()
    if not _master_tts_enabled(settings):
        return False
    if not _effective_glasses_tts_enabled():
        return False
    return bool(_resolve_sink_target(settings, LOCAL_SINK_ROLE_GLASSES))


def _local_sink_session_for_role(settings: dict, role: str) -> ClientSession:
    interpretation_enabled = _effective_interpretation_enabled()
    if role == LOCAL_SINK_ROLE_ROOM:
        return ClientSession(
            send_audio=True,
            voice_mode=_effective_tts_voice_mode(),
            preferred_language=resolve_room_sink_language(settings),
            interpretation_mode=settings.get(SETTINGS_LOCAL_SINK_MODE, "translation"),
            audio_format="wav-pcm",
            delivery_mode="consecutive" if interpretation_enabled else "simultaneous",
            transport="room_sink",
        )
    if role == LOCAL_SINK_ROLE_GLASSES:
        return ClientSession(
            send_audio=True,
            voice_mode=_effective_tts_voice_mode(),
            preferred_language=resolve_glasses_sink_language(settings),
            interpretation_mode=settings.get(SETTINGS_LOCAL_SINK_MODE, "translation"),
            audio_format="wav-pcm",
            delivery_mode="simultaneous",
            transport="glasses_sink",
        )
    return ClientSession(
        send_audio=True,
        voice_mode=_effective_tts_voice_mode(),
        preferred_language=resolve_local_sink_language(settings),
        interpretation_mode=settings.get(SETTINGS_LOCAL_SINK_MODE, "translation"),
        audio_format="wav-pcm",
        delivery_mode="simultaneous",
        transport="bt_headset",
    )


def register_local_sink_listener(role: str = LOCAL_SINK_ROLE_ADMIN) -> LocalSinkListener:
    """Instantiate + register the local-sink listener into the audio fan-out.

    Reads listen prefs from the persisted settings store; defaults
    target English translation-only output suitable for a BT-mic
    interpreter scenario.
    """
    settings = _load_settings_override()
    listener = LocalSinkListener(
        target_node=_resolve_sink_target(settings, role),
        role=role,
        echo_guard=role == LOCAL_SINK_ROLE_ROOM,
    )
    pref = _local_sink_session_for_role(settings, role)
    state._audio_out_clients.add(listener)
    state._audio_out_prefs[listener] = pref
    logger.info(
        "local-sink listener registered: role=%s language=%s mode=%s voice=%s target=%s",
        listener.role,
        pref.preferred_language,
        pref.interpretation_mode,
        pref.voice_mode,
        listener._target_node or "<default>",
    )
    return listener


def ensure_local_sink_listener_registered() -> LocalSinkListener | None:
    """Ensure the configured admin/room/glasses sinks are present in the
    audio fan-out, and nothing else is.

    Bluetooth/PipeWire route changes can leave a persisted sink valid while
    the in-process listener has been removed or still points at an old
    node. This is deliberately cheap: it only touches in-memory listener
    state and does not spawn ``pw-cat`` until the next audio delivery.

    The admin/room pair and the glasses role are gated independently:
    ``should_enable_local_sink()`` covers admin/room (the ``tts_enabled``
    toggle), ``should_enable_glasses_sink()`` covers glasses (its own
    toggle + sink + language) - the glasses are a separate physical A2DP
    device an operator may want on while the room/admin sinks are off, or
    vice versa. Building ``desired_roles`` from both gates and then
    running every present listener through one present-vs-desired diff
    keeps a single purge/register/retarget path for all three roles: a
    role that isn't desired (whichever gate turned it off) is unregistered
    the same way, including the all-off case where ``desired_roles`` ends
    up empty and every ``LocalSinkListener`` is purged. Without that purge,
    ``_listener_tts_demand`` keeps returning a non-empty set, the TTS
    producer keeps enqueueing segments that have no real sink to deliver
    to, ``state.tts_in_flight`` accumulates, and the health evaluator
    fires the "TTS stalled" badge despite the UI showing outputs off.
    """
    settings = _load_settings_override()
    desired_roles = []
    if should_enable_local_sink():
        if _track_enabled(settings, LOCAL_SINK_ROLE_ADMIN) and _resolve_sink_target(
            settings, LOCAL_SINK_ROLE_ADMIN
        ):
            desired_roles.append(LOCAL_SINK_ROLE_ADMIN)
        if _track_enabled(settings, LOCAL_SINK_ROLE_ROOM) and _resolve_safe_room_sink_target(
            settings
        ):
            desired_roles.append(LOCAL_SINK_ROLE_ROOM)
    if should_enable_glasses_sink():
        desired_roles.append(LOCAL_SINK_ROLE_GLASSES)
    first: LocalSinkListener | None = None
    for client in list(state._audio_out_clients):
        if not isinstance(client, LocalSinkListener):
            continue
        role = getattr(client, "role", LOCAL_SINK_ROLE_ADMIN)
        if role not in desired_roles:
            unregister_local_sink_listener(client)
            continue
        client.retarget(_resolve_sink_target(settings, role))
        pref = state._audio_out_prefs.get(client)
        if pref is not None:
            muted = getattr(pref, "delivery_mode", "simultaneous") == "drop"
            replacement = _local_sink_session_for_role(settings, role)
            pref.transport = replacement.transport
            pref.voice_mode = replacement.voice_mode
            pref.preferred_language = replacement.preferred_language
            pref.interpretation_mode = replacement.interpretation_mode
            if not muted:
                pref.delivery_mode = replacement.delivery_mode
        first = first or client
        if role in desired_roles:
            desired_roles.remove(role)
    for role in desired_roles:
        client = register_local_sink_listener(role)
        first = first or client
    return first


def unregister_local_sink_listener(listener: LocalSinkListener) -> None:
    """Remove the listener from the fan-out + tear down its subprocess.

    Safe to call multiple times; idempotent on the state set + dict.
    """
    state._audio_out_clients.discard(listener)
    state._audio_out_prefs.pop(listener, None)
    listener.shutdown()
