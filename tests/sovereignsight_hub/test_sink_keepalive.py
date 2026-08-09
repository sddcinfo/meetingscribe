"""SinkKeepalive lifecycle with an injected fake spawn + probe.

No real Bluetooth or PipeWire: ``spawn`` (pw-cat) and ``probe`` (pw-dump) are
replaced by a :class:`FakePipeWire` whose node graph the test drives directly.
Proves resolve-by-MAC, first-activation gating, respawn on exit, the two hard
start failures (unresolved sink, never active), and clean stop.
"""

from __future__ import annotations

import asyncio

from sovereignsight_hub.sink_keepalive import SinkKeepalive

MAC = "0C:86:29:CB:0C:B0"
NODE = "bluez_output.0C_86_29_CB_0C_B0.1"


class FakeProc:
    """A pw-cat stand-in: ``wait`` blocks until the test ends it."""

    def __init__(self) -> None:
        self.pid = 4242
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False
        self._exited = asyncio.Event()

    async def wait(self) -> int:
        await self._exited.wait()
        return self.returncode  # type: ignore[return-value]

    def finish(self, rc: int = 0) -> None:
        if self.returncode is None:
            self.returncode = rc
        self._exited.set()

    def terminate(self) -> None:
        self.terminated = True
        self.finish(-15)

    def kill(self) -> None:
        self.killed = True
        self.finish(-9)


class FakePipeWire:
    """Injected spawn + probe backed by a controllable node graph."""

    def __init__(self, *, present: bool = True, activate: bool = True) -> None:
        # ``present`` = the glasses sink appears in pw-dump; ``activate`` = a
        # spawned stream flips that sink to running (a false value models a sink
        # that stays suspended, so the keepalive never confirms active).
        self.present = present
        self.activate = activate
        self.state = "suspended"
        self.procs: list[FakeProc] = []

    async def probe(self) -> list:
        nodes: list = [
            # A decoy sink so resolve/state must actually filter by name, not
            # just grab the first Audio/Sink.
            {
                "type": "PipeWire:Interface:Node",
                "info": {
                    "state": "running",
                    "props": {"node.name": "alsa_output.decoy", "media.class": "Audio/Sink"},
                },
            }
        ]
        if self.present:
            nodes.append(
                {
                    "type": "PipeWire:Interface:Node",
                    "info": {
                        "state": self.state,
                        "props": {"node.name": NODE, "media.class": "Audio/Sink"},
                    },
                }
            )
        return nodes

    async def spawn(self, node_name: str, wav_path: str) -> FakeProc:
        assert node_name == NODE
        proc = FakeProc()
        self.procs.append(proc)
        if self.activate:
            self.state = "running"
        return proc


def _mk(pw: FakePipeWire, **overrides) -> SinkKeepalive:
    kw = dict(
        mac=MAC,
        spawn=pw.spawn,
        probe=pw.probe,
        wav_seconds=1,
        ready_timeout_s=2.0,
        activate_timeout_s=1.0,
        poll_interval_s=0.01,
        backoff_min_s=0.01,
        backoff_max_s=0.05,
        healthy_min_s=0.0,
        terminate_timeout_s=0.5,
    )
    kw.update(overrides)
    return SinkKeepalive(**kw)


async def _until(pred, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if pred():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met within timeout")


async def test_resolve_by_mac_picks_the_bluez_sink():
    pw = FakePipeWire()
    ka = _mk(pw)
    assert await ka.resolve_sink_node() == NODE


async def test_resolve_falls_back_to_mac_when_hint_absent():
    pw = FakePipeWire()
    ka = _mk(pw, configured_sink="bluez_output.DE_AD_BE_EF_00_00.1")  # not in the graph
    assert await ka.resolve_sink_node() == NODE


async def test_resolve_prefers_live_hint():
    pw = FakePipeWire()
    ka = _mk(pw, configured_sink=NODE)
    assert await ka.resolve_sink_node() == NODE


async def test_start_sets_ready_when_node_runs():
    pw = FakePipeWire()
    ka = _mk(pw)
    await ka.start()
    try:
        assert ka.ready.is_set() is True
        assert len(pw.procs) == 1
    finally:
        await ka.stop()
    assert ka.ready.is_set() is False


async def test_exit_clears_ready_then_respawn_resets():
    pw = FakePipeWire()
    ka = _mk(pw)
    await ka.start()
    first = pw.procs[0]
    assert ka.ready.is_set() is True

    # The pw-cat stream ends (WAV ran out): the supervisor clears ready, respawns
    # immediately, and re-confirms the sink active on the fresh stream.
    first.finish(rc=0)
    await _until(lambda: len(pw.procs) == 2 and ka.ready.is_set())
    assert pw.procs[1] is not first
    await ka.stop()


async def test_start_best_effort_when_sink_never_resolves():
    # No glasses A2DP sink means no TTS-audio path to raise the banner, so the
    # lens runs unimpeded: start does not raise, sets ready, and spawns nothing.
    pw = FakePipeWire(present=False)
    ka = _mk(pw)
    await ka.start()
    assert ka.ready.is_set() is True
    assert pw.procs == []
    await ka.stop()


async def test_start_best_effort_when_sink_never_goes_active():
    # A sink stuck suspended (a wedged transport) must NOT take the lens down:
    # start returns without raising and ready stays clear, but the silent stream
    # is running so the transport can still catch up and set ready later.
    pw = FakePipeWire(activate=False)
    ka = _mk(pw, ready_timeout_s=0.5)
    await ka.start()
    try:
        assert ka.ready.is_set() is False
        assert len(pw.procs) == 1
    finally:
        await ka.stop()


async def test_stop_terminates_process_and_clears_ready():
    pw = FakePipeWire()
    ka = _mk(pw)
    await ka.start()
    proc = pw.procs[0]

    await ka.stop()

    assert proc.terminated is True
    assert proc.returncode is not None
    assert ka.ready.is_set() is False
    await ka.stop()  # idempotent, best-effort
