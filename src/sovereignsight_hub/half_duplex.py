"""Half-duplex audio-session gate: suppress the mic while TTS is playing.

The glasses mic and the TTS speaker share the room. If the mic keeps capturing
while a translated reply plays, ASR hears the TTS and transcribes it, which then
gets translated and spoken again: a feedback loop. This gate is the single piece
of shared state both directions consult so only one is live at a time
(half-duplex).

State machine::

    LISTENING --begin_playback--> SPEAKING --end_playback--> LISTENING
        ^                             |
        +---------barge_in------------+   (cancel: the wearer talks over the TTS)

* The mic bridge reads :attr:`mic_open` before writing each PCM frame (it already
  does, via workstream A). ``mic_open`` is True in LISTENING, and also True once
  a playback window's deadline passes even without an explicit ``end_playback``,
  so a dropped end signal cannot wedge the mic shut forever. This mirrors
  meeting-scribe's own ``local_tts_playback_until`` echo-suppression deadline.
* The speaker bridge reads :attr:`cancelled` between sends so a barge-in stops an
  in-progress utterance immediately, and calls :meth:`begin_playback` /
  :meth:`end_playback` around each utterance.

The clock is injectable so the deadline path is deterministically testable.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from enum import Enum


class SessionState(Enum):
    LISTENING = "listening"  # mic open, no TTS playing
    SPEAKING = "speaking"  # TTS playing, mic suppressed


class HalfDuplexGate:
    """Open/closed gate the mic pump consults, plus a barge-in cancel signal.

    Construct with no arguments for the default (system clock, no barge-in
    callback); both are keyword-optional so existing call sites keep working.
    """

    def __init__(
        self,
        *,
        on_barge_in: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._on_barge_in = on_barge_in
        self._state = SessionState.LISTENING
        self._suppress_until = 0.0
        self._cancelled = False
        # Observability for tests + logs.
        self.playbacks = 0
        self.barge_ins = 0

    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def mic_open(self) -> bool:
        """True when the mic pump may write PCM.

        Open in LISTENING; also open once a SPEAKING window overruns its
        deadline (the safety net against a lost ``end_playback``).
        """
        if self._state is SessionState.LISTENING:
            return True
        return self._clock() >= self._suppress_until

    @property
    def playback_active(self) -> bool:
        """True while a TTS utterance is (still) playing and not cancelled."""
        return self._state is SessionState.SPEAKING and not self._cancelled

    @property
    def cancelled(self) -> bool:
        """True once a barge-in cancels the current playback (reset on next begin)."""
        return self._cancelled

    def begin_playback(self, expected_duration_s: float) -> None:
        """Enter SPEAKING for ``expected_duration_s`` seconds and suppress the mic."""
        self._state = SessionState.SPEAKING
        self._cancelled = False
        self._suppress_until = self._clock() + max(0.0, expected_duration_s)
        self.playbacks += 1

    def end_playback(self) -> None:
        """Playback finished normally: return to LISTENING and reopen the mic."""
        self._state = SessionState.LISTENING
        self._suppress_until = 0.0

    def barge_in(self) -> bool:
        """The wearer talks over the TTS: cancel playback, reopen the mic.

        Returns True if there was an active playback to cancel. Invokes the
        ``on_barge_in`` callback (used to stop the audio-out sink) exactly once
        per real barge-in. A no-op (returns False) when already LISTENING.
        """
        if self._state is not SessionState.SPEAKING:
            return False
        self._cancelled = True
        self._state = SessionState.LISTENING
        self._suppress_until = 0.0
        self.barge_ins += 1
        if self._on_barge_in is not None:
            self._on_barge_in()
        return True
