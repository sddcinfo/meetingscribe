"""Half-duplex gate state machine: suppression, deadline safety, barge-in."""

from __future__ import annotations

from sovereignsight_hub.half_duplex import HalfDuplexGate, SessionState


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def test_default_state_is_listening_mic_open():
    gate = HalfDuplexGate()
    assert gate.state is SessionState.LISTENING
    assert gate.mic_open is True
    assert gate.playback_active is False
    assert gate.cancelled is False


def test_begin_playback_suppresses_mic():
    clock = FakeClock()
    gate = HalfDuplexGate(clock=clock)
    gate.begin_playback(2.0)
    assert gate.state is SessionState.SPEAKING
    assert gate.mic_open is False
    assert gate.playback_active is True
    assert gate.playbacks == 1


def test_end_playback_reopens_mic():
    gate = HalfDuplexGate(clock=FakeClock())
    gate.begin_playback(2.0)
    gate.end_playback()
    assert gate.state is SessionState.LISTENING
    assert gate.mic_open is True
    assert gate.playback_active is False


def test_deadline_reopens_mic_without_end_signal():
    clock = FakeClock()
    gate = HalfDuplexGate(clock=clock)
    gate.begin_playback(1.0)
    assert gate.mic_open is False
    clock.advance(1.5)  # overrun the window, no end_playback arrived
    assert gate.mic_open is True  # safety net: mic must not wedge shut
    # The deadline only guards the mic. It must NOT cancel the utterance: a
    # too-short estimate should never truncate a still-streaming reply.
    assert gate.playback_active is True


def test_barge_in_cancels_active_playback():
    fired: list[int] = []
    gate = HalfDuplexGate(on_barge_in=lambda: fired.append(1), clock=FakeClock())
    gate.begin_playback(5.0)
    assert gate.barge_in() is True
    assert gate.cancelled is True
    assert gate.state is SessionState.LISTENING
    assert gate.mic_open is True
    assert gate.playback_active is False
    assert fired == [1]
    assert gate.barge_ins == 1


def test_barge_in_noop_when_listening():
    fired: list[int] = []
    gate = HalfDuplexGate(on_barge_in=lambda: fired.append(1))
    assert gate.barge_in() is False
    assert fired == []
    assert gate.barge_ins == 0


def test_begin_playback_clears_prior_cancel():
    gate = HalfDuplexGate(clock=FakeClock())
    gate.begin_playback(5.0)
    gate.barge_in()
    assert gate.cancelled is True
    gate.begin_playback(5.0)  # a new utterance
    assert gate.cancelled is False
    assert gate.playback_active is True
