"""Audio-out sinks + speaker routing for the TTS path (mirror of the mic side).

DECOMPILE-ONLY, NEEDS HARDWARE VALIDATION. Where the mic side reads ``AudioData``
off ch5 and decodes it, this side takes encoded ``AudioData`` submessages, wraps
each in the MessageProto AUDIO envelope, and sends it to the glasses via the inmo
driver's transport (which applies aa55 + CRC). No live glasses are touched here;
the Inmo sink runs only in the coordinated hardware spike.

Speaker routing
===============

The GO3 companion app (``InmoTranslateClientManage`` in the decompile) plays TTS
through two distinct destinations:

* ``sendTTS`` / ``speakerPlayback`` -> the glasses' own audio device, so the
  wearer hears it. This is the INTERNAL route: the other party's speech,
  translated, played into your ear.
* ``sendTTSBroadcastOther`` / ``savedBroadcastOtherState`` -> an external
  speaker (the INMO Speaker accessory), so the other party hears it out loud.
  This is the EXTERNAL route: your own reply, translated, broadcast to them.

So the mapping the caller cares about is:

    direction "self"  (your reply)          -> SpeakerRoute.EXTERNAL
    direction "other" (their speech)        -> SpeakerRoute.INTERNAL

How that route reaches the wire is the open, decompile-only question (see the
README "Audio-out + routing assumptions"). The app realizes it host-side with
Android ``AudioTrack.setPreferredDevice``, NOT on ch5, so on our ch5-encode path
the plausible realizations are (all NEEDS HARDWARE VALIDATION):

1. ``TranslationSetting.translateSelfSound`` (field 5): YES(1) enables the
   self-voice / broadcast-other case, NOT(0) is the default internal case. We
   surface this as :attr:`SpeakerRoute.translate_self_sound` for the caller to
   fold into the translation setting it already sends.
2. A dedicated speaker-target control message sent before the AudioData stream.
3. Purely a host-side output-device selection, never on ch5 at all.

The sink therefore stamps the route onto every send and logs it; it does not
fabricate an unvalidated control message. The mapping and hypotheses are the
deliverable, the exact bytes are a hardware-spike item.
"""

from __future__ import annotations

import logging
from enum import Enum
from typing import Protocol

from .opus_encode import wrap_audio_envelope

logger = logging.getLogger(__name__)


class SpeakerRoute(Enum):
    """Where a TTS utterance should play."""

    INTERNAL = "internal"  # glasses' own speaker; the wearer hears it
    EXTERNAL = "external"  # INMO Speaker / broadcast-other; the other party hears it

    @property
    def translate_self_sound(self) -> int:
        """Best-guess ``TranslateSelfSound`` value for this route (mdl hypothesis 1).

        EXTERNAL (broadcast-other, your reply out loud) lines up with
        ``TranslateSelfSound.YES``(1); INTERNAL is the default ``NOT``(0). Wire
        realization NEEDS HARDWARE VALIDATION (see module docstring / README).
        """
        return 1 if self is SpeakerRoute.EXTERNAL else 0

    @property
    def target_description(self) -> str:
        if self is SpeakerRoute.EXTERNAL:
            return "external INMO Speaker (broadcast-other: the other party hears it)"
        return "internal glasses speaker (the wearer hears it)"


_DIRECTION_TO_ROUTE = {
    "self": SpeakerRoute.EXTERNAL,
    "other": SpeakerRoute.INTERNAL,
}


def route_for_direction(direction: str) -> SpeakerRoute:
    """Map a translation direction to a speaker route; raise on anything else."""
    try:
        return _DIRECTION_TO_ROUTE[direction]
    except KeyError:
        raise ValueError(
            f"direction must be one of {sorted(_DIRECTION_TO_ROUTE)}, got {direction!r}"
        ) from None


def parse_route(route: str) -> SpeakerRoute:
    """Coerce a route name (``internal``/``external``) to a :class:`SpeakerRoute`."""
    try:
        return SpeakerRoute(route)
    except ValueError:
        raise ValueError(
            f"route must be one of {[r.value for r in SpeakerRoute]}, got {route!r}"
        ) from None


class AudioOutSink(Protocol):
    """A prepared audio-out target that accepts ``AudioData`` submessages."""

    route: SpeakerRoute

    def open(self) -> None: ...

    def send(self, audiodata: bytes) -> None: ...

    def close(self) -> None: ...


class InmoAudioOutSink:
    """Real sink: wrap each AudioData in the AUDIO envelope and send it on ch5.

    HARDWARE PATH, never exercised offline or in tests. Every Bluetooth touch is
    lazy-imported from the inmo driver so importing this module needs no BlueZ.
    ``open`` bonds + connects (or adopts an existing session for the shared-link
    case); ``send`` frames the envelope via the driver's ``send_payload`` (aa55 +
    CRC). Routing is stamped + logged, not encoded, pending the hardware spike.
    """

    def __init__(
        self,
        *,
        mac: str,
        route: SpeakerRoute = SpeakerRoute.INTERNAL,
        session: object | None = None,
    ) -> None:
        self.mac = mac
        self.route = route
        self._session = session
        self._owns_session = session is None
        self.messages_sent = 0
        self.bytes_sent = 0

    def open(self) -> None:
        if self._session is None:
            from inmo_go3.core import transport

            transport.ensure_bond(self.mac)
            self._session = transport.connect(self.mac)
        logger.info(
            "inmo audio-out sink open: mac=%s route=%s -> %s (NEEDS HARDWARE VALIDATION)",
            self.mac,
            self.route.value,
            self.route.target_description,
        )

    def send(self, audiodata: bytes) -> None:
        if self._session is None:
            raise RuntimeError("open() must run before send()")
        envelope = wrap_audio_envelope(audiodata)
        self._session.send_payload(envelope)
        self.messages_sent += 1
        self.bytes_sent += len(envelope)

    def close(self) -> None:
        if self._session is not None and self._owns_session:
            self._session.close()
        self._session = None
        logger.info(
            "inmo audio-out sink closed: messages=%d bytes=%d",
            self.messages_sent,
            self.bytes_sent,
        )


class FakeAudioOutSink:
    """Offline sink: record the frames it would send, wrapped, for inspection.

    Used by ``--dry-run`` and tests. It performs the real envelope wrap (so the
    wrap is exercised) and stores each envelope with the active route, but sends
    nothing anywhere.
    """

    def __init__(self, *, route: SpeakerRoute = SpeakerRoute.INTERNAL) -> None:
        self.route = route
        self.sent: list[bytes] = []
        self.messages_sent = 0
        self.bytes_sent = 0

    def open(self) -> None:
        logger.info(
            "[dry-run] audio-out sink open: route=%s -> %s",
            self.route.value,
            self.route.target_description,
        )

    def send(self, audiodata: bytes) -> None:
        envelope = wrap_audio_envelope(audiodata)
        self.sent.append(envelope)
        self.messages_sent += 1
        self.bytes_sent += len(envelope)

    def close(self) -> None:
        logger.info(
            "[dry-run] audio-out sink closed: messages=%d bytes=%d",
            self.messages_sent,
            self.bytes_sent,
        )
