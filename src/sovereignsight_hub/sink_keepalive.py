"""Hold the glasses A2DP transport open with a silent keepalive stream.

The lens shows no translation because of a Bluetooth transport race, not a
pipeline bug: when English TTS streams to the glasses A2DP sink, the sink
SUSPENDS on idle between utterances. The next utterance re-acquires the
transport and the glasses raise a full-screen "<hostname> Connected" banner
that REPLACES the translation lens. ch5 caption writes still land, so nothing
errors, the lens is just covered. With audio flowing continuously the lens
renders fine.

So while a lens-display meeting is up, keep the transport continuously
acquired by playing a real WAV of silence into the sink in a respawn loop. The
transport is then acquired ONCE (one banner in the pre-caption idle window)
and held, never re-acquired mid-caption.

``pw-cat`` uses libsndfile and rejects raw ``/dev/zero`` ("Format not
recognised"), so the keepalive plays a generated silent WAV file and respawns
it the instant it ends (a ~100 ms respawn gap is far under the sink's
several-second idle-suspend timeout, so the transport is never released).

The sink node is resolved AUTHORITATIVELY at runtime by MAC from ``pw-dump``,
never hardcoded. ``spawn`` (pw-cat) and ``probe`` (pw-dump) are injectable so
the whole lifecycle is unit-testable with no real Bluetooth or PipeWire.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import tempfile
import wave
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

logger = logging.getLogger(__name__)


class SinkKeepaliveError(RuntimeError):
    """The glasses A2DP sink could not be held open (resolve or activate failed)."""


class KeepaliveProcess(Protocol):
    """The pw-cat subprocess surface the supervisor drives."""

    pid: int | None
    returncode: int | None

    async def wait(self) -> int: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...


ProbeFn = Callable[[], Awaitable[list]]
SpawnFn = Callable[[str, str], Awaitable[KeepaliveProcess]]


async def _default_probe() -> list:
    """Run ``pw-dump`` and return the parsed JSON graph (empty list on any error)."""
    proc = await asyncio.create_subprocess_exec(
        "pw-dump",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await proc.communicate()
    try:
        data = json.loads(stdout or b"[]")
    except json.JSONDecodeError, ValueError:
        return []
    return data if isinstance(data, list) else []


async def _default_spawn(node_name: str, wav_path: str) -> KeepaliveProcess:
    """Play the silent WAV into ``node_name`` (pw-cat reads rate/format from the header)."""
    return await asyncio.create_subprocess_exec(
        "pw-cat",
        "-p",
        "--target",
        node_name,
        wav_path,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )


def _node_props(obj: Any) -> dict | None:
    """Return a ``PipeWire:Interface:Node`` object's ``info.props``, else None."""
    if not isinstance(obj, dict) or obj.get("type") != "PipeWire:Interface:Node":
        return None
    info = obj.get("info")
    if not isinstance(info, dict):
        return None
    props = info.get("props")
    return props if isinstance(props, dict) else None


def _state_of(objects: list, node_name: str) -> str | None:
    """The live ``info.state`` of the node named ``node_name`` (``running`` while streaming)."""
    for obj in objects:
        props = _node_props(obj)
        if props is not None and props.get("node.name") == node_name:
            return obj["info"].get("state")
    return None


class SinkKeepalive:
    """Keep the glasses A2DP sink transport acquired with a silent respawn loop."""

    def __init__(
        self,
        *,
        mac: str | None,
        configured_sink: str | None = None,
        spawn: SpawnFn | None = None,
        probe: ProbeFn | None = None,
        rate: int = 16000,
        wav_seconds: int = 600,
        ready_timeout_s: float = 4.0,
        activate_timeout_s: float = 5.0,
        poll_interval_s: float = 0.2,
        backoff_min_s: float = 0.2,
        backoff_max_s: float = 5.0,
        healthy_min_s: float = 2.0,
        terminate_timeout_s: float = 2.0,
    ) -> None:
        self.mac = mac
        self.configured_sink = configured_sink
        self._spawn = spawn or _default_spawn
        self._probe = probe or _default_probe
        self._rate = rate
        self._wav_seconds = wav_seconds
        self._ready_timeout_s = ready_timeout_s
        self._activate_timeout_s = activate_timeout_s
        self._poll_interval_s = poll_interval_s
        self._backoff_min_s = backoff_min_s
        self._backoff_max_s = backoff_max_s
        # A stream that survives at least this long counts as healthy: it exited
        # because the WAV ran out, so respawn immediately (hold the transport).
        # A shorter-lived exit is a repeated failure, so apply bounded backoff.
        self._healthy_min_s = healthy_min_s
        self._terminate_timeout_s = terminate_timeout_s
        # Set while the sink is confirmed streaming (state=running). Callers gate
        # lens sends on it: a respawn clears it, so captions PAUSE across the gap
        # rather than racing the re-acquire banner.
        self.ready = asyncio.Event()
        self._node_name: str | None = None
        self._wav_path: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._proc: KeepaliveProcess | None = None

    async def resolve_sink_node(self) -> str | None:
        """Resolve the glasses A2DP sink node.name: the hint if live, else by MAC.

        The configured-sink hint wins only when it actually resolves to a live
        ``Audio/Sink`` node; otherwise scan ``pw-dump`` for the bluez sink whose
        node.name starts with ``bluez_output.<mac_underscores>`` (any suffix:
        ``.1``, ``.a2dp-sink``, an endpoint id). Returns None when nothing matches.
        """
        objects = await self._probe()
        if self.configured_sink and self._hint_is_live(objects):
            return self.configured_sink
        if not self.mac:
            return None
        prefix = f"bluez_output.{self.mac.replace(':', '_')}".upper()
        for obj in objects:
            props = _node_props(obj)
            if props is None or props.get("media.class") != "Audio/Sink":
                continue
            name = props.get("node.name") or ""
            if name.upper().startswith(prefix):
                return name
        return None

    def _hint_is_live(self, objects: list) -> bool:
        for obj in objects:
            props = _node_props(obj)
            if props is None or props.get("media.class") != "Audio/Sink":
                continue
            if props.get("node.name") == self.configured_sink:
                return True
        return False

    async def start(self) -> None:
        """Resolve the sink, launch the supervisor, wait briefly for the first hold.

        BEST-EFFORT: never raises and never takes the lens down. No glasses A2DP
        sink resolving means no TTS-audio path to raise the re-acquire banner, so
        it sets ``ready`` and returns (the lens runs unimpeded). If the transport
        does not confirm held within ``ready_timeout_s`` (a slow or wedged link)
        it logs and returns with the supervisor still streaming silence: the lens
        runs, and ``ready`` sets if/when the sink stops being suspended. A dead
        lens is far worse than an occasional banner, so this is deliberately soft.
        """
        node = await self.resolve_sink_node()
        if node is None:
            logger.warning(
                "sink keepalive: no A2DP Audio/Sink resolved for glasses MAC %s; "
                "running the lens without a transport hold (best-effort)",
                self.mac,
            )
            self.ready.set()
            return
        self._node_name = node
        self._wav_path = self._write_silence_wav()
        logger.info(
            "sink keepalive: holding %s open (%ds silent WAV %s)",
            node,
            self._wav_seconds,
            self._wav_path,
        )
        self._task = asyncio.create_task(self._supervise(), name="sink-keepalive")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.ready.wait(), timeout=self._ready_timeout_s)
        if not self.ready.is_set():
            logger.warning(
                "sink keepalive: %s not confirmed held within %.1fs; running the "
                "lens best-effort (a caption may briefly show a banner until the "
                "transport holds)",
                node,
                self._ready_timeout_s,
            )

    async def stop(self) -> None:
        """Cancel the supervisor, terminate pw-cat, clear ready, remove the WAV.

        Idempotent and best-effort. The live process handle is captured BEFORE
        the task is cancelled: the supervisor's own finally clears ``_proc`` on
        cancellation, so reading it afterward would miss a still-running pw-cat.
        """
        task = self._task
        self._task = None
        proc = self._proc
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if proc is not None:
            await self._terminate(proc)
        self._proc = None
        self.ready.clear()
        self._remove_wav()

    def _write_silence_wav(self) -> str:
        """Generate a long mono s16 WAV of silence to a temp path (pw-cat needs a real file)."""
        fd, path = tempfile.mkstemp(prefix="sink-keepalive-", suffix=".wav")
        os.close(fd)
        second = b"\x00\x00" * self._rate
        with wave.open(path, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(self._rate)
            for _ in range(self._wav_seconds):
                wav.writeframes(second)
        return path

    def _remove_wav(self) -> None:
        path = self._wav_path
        self._wav_path = None
        if path:
            with contextlib.suppress(OSError):
                os.remove(path)

    async def _supervise(self) -> None:
        """Keep ONE pw-cat streaming silence to the sink; respawn only on exit.

        A live stream is NEVER torn down just because the sink has not confirmed
        held yet: killing it to respawn only hammers the A2DP transport acquire
        and wedges it (the sink then sticks suspended, which is exactly the bug
        this prevents). A concurrent watcher sets ``ready`` from the live node
        state instead, and a respawn happens only when pw-cat actually exits (the
        silent WAV ran out); the respawn gap stays far under the idle-suspend
        timeout, so the transport is not released.
        """
        assert self._node_name is not None and self._wav_path is not None
        loop = asyncio.get_running_loop()
        backoff = self._backoff_min_s
        while True:
            started = loop.time()
            try:
                proc = await self._spawn(self._node_name, self._wav_path)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("sink keepalive: pw-cat spawn failed for %s", self._node_name)
                await asyncio.sleep(backoff)
                backoff = self._grow_backoff(backoff)
                continue
            self._proc = proc
            logger.info(
                "sink keepalive: streaming silence to %s (pid=%s)",
                self._node_name,
                getattr(proc, "pid", None),
            )
            watch = asyncio.ensure_future(self._watch_state())
            try:
                rc = await proc.wait()
            finally:
                watch.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watch
                self.ready.clear()
                self._proc = None
            elapsed = loop.time() - started
            logger.info(
                "sink keepalive: pw-cat to %s exited rc=%s after %.1fs; respawning",
                self._node_name,
                rc,
                elapsed,
            )
            if elapsed < self._healthy_min_s:
                await asyncio.sleep(backoff)
                backoff = self._grow_backoff(backoff)
            else:
                backoff = self._backoff_min_s

    async def _watch_state(self) -> None:
        """Set ``ready`` while the sink transport is held, clear it when released.

        The re-acquire banner fires on a ``suspended -> running`` transition, so a
        sink that is ``running`` or ``idle`` (transport acquired) is safe and sets
        ``ready``; only ``suspended`` (or a vanished node) clears it. Polls until
        the supervisor cancels it on stream exit; never touches the process.
        """
        while True:
            objects = await self._probe()
            st = _state_of(objects, self._node_name or "")
            if st in ("running", "idle"):
                if not self.ready.is_set():
                    logger.info("sink keepalive: %s held (state=%s)", self._node_name, st)
                self.ready.set()
            else:
                self.ready.clear()
            await asyncio.sleep(self._poll_interval_s)

    def _grow_backoff(self, current: float) -> float:
        return min(current * 2, self._backoff_max_s)

    async def _terminate(self, proc: KeepaliveProcess) -> None:
        """SIGTERM the process, wait the bound, escalate to SIGKILL if it lingers."""
        if getattr(proc, "returncode", None) is not None:
            return
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.terminate()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=self._terminate_timeout_s)
        if getattr(proc, "returncode", None) is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
