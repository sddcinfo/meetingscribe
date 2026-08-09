"""GO-key and temple-touchpad gesture decoding for the inbound aa55 ch5 stream.

Lives in the hub, not the vendored ``inmo_go3`` driver, on purpose: this is
meeting-scribe's interpretation of the glasses control protocol (which button
does what), and the hub package has no sibling editable install to shadow it,
whereas ``inmo_go3`` is imported from ``repos/INMO-go3`` on a dev box. It reuses
only the driver primitives that exist in every ``inmo_go3`` copy (framing,
``parse_fields``, ``parse_ble_central`` + ``go_key_gesture``, and the stable
``EnvelopeField`` / ``RingKeyCode`` enums) and defines the newer submessage
constants locally.

One physical GO-key press is emitted redundantly on up to three inbound carriers
(established from the iOS app and the decompiled Android app):

- SoundTrigger:  msg_type SOUND_EVENT(27), carrier soundTrigger (envelope field
                 30), event(1) = SoundEventType {SINGLE_CLICK=11, LONG_PRESS=10}.
- Temple touch:  msg_type INTERACTION_EVENTS(7), carrier touch (envelope field
                 24), action_gesture(2) = TouchActionType (single click is 0,
                 the proto3 default, so it is omitted on the wire and invisible
                 here).
- Ring:          msg_type BLE_CENTRAL(31), carrier bleCentral (envelope field
                 32), keyReport(8).keyCode(1) = RingKeyCode {goClick=8,
                 goLongPress=9, touchSlideLeft=1, touchSlideRight=2}.

Each carrier arrives as its own envelope in its own frame, so a single physical
press lands as up to three separate frames. ``classify_go_key`` decodes every
frame in a batch into an ordered list of raw observations (never collapsing the
mirrors, so an independent action riding the same batch is not dropped);
``GoKeyNormalizer`` then collapses the cross-carrier mirrors of one press into a
single gesture.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from enum import Enum, IntEnum, auto

from inmo_go3.core import enums as E
from inmo_go3.core.framing import Frame, iter_frames, parse_frame
from inmo_go3.core.messages import go_key_gesture, parse_ble_central
from inmo_go3.core.protobuf import parse_fields


# Submessage constants for the sound + touch carriers. Defined here rather than
# in the vendored driver's enums so the decoder does not depend on a driver enum
# addition landing in both the vendored copy and the dev-box sibling checkout.
class SoundEventType(IntEnum):
    """SoundTrigger.event values for the GO-key (other tones are ignored)."""

    LONG_PRESS = 10
    SINGLE_CLICK = 11


class SoundTriggerField(IntEnum):
    EVENT = 1


class TpCommandField(IntEnum):
    ACTION_GESTURE = 2


class TouchActionType(IntEnum):
    """Temple touchpad action_gesture values (a subset of the firmware set)."""

    TOUCH_SINGLE_CLICK = 0
    TOUCH_DOUBLE_CLICK = 1
    TOUCH_TRIPLE = 2
    TOUCH_SLIDE = 3
    SWIPE_X_ADD = 4
    SWIPE_X_MINUS = 5
    SWIPE_Y_ADD = 6
    SWIPE_Y_MINUS = 7
    PRESS_AND_HOLD = 8


# A batch as received: Frame objects, raw per-frame bytes, or one byte blob to
# split on the aa55 magic.
FrameBatch = Iterable["Frame | bytes | bytearray"] | bytes | bytearray


class GoGesture(Enum):
    """A decoded, carrier-independent glasses gesture the controller acts on."""

    CLICK = auto()
    LONG_PRESS = auto()
    DOUBLE_CLICK = auto()
    TRIPLE = auto()
    SWIPE_UP = auto()
    SWIPE_DOWN = auto()
    SWIPE_FWD = auto()
    SWIPE_BACK = auto()
    RING_PREV = auto()
    RING_NEXT = auto()


@dataclass(frozen=True)
class Observation:
    """One raw per-carrier decode. ``seq`` preserves batch order for the normalizer."""

    carrier: str
    gesture: GoGesture
    seq: int


def _first_field(fields: list[tuple[int, int, object]], field_no: int) -> object:
    for f, _wire, value in fields:
        if f == field_no:
            return value
    return None


def parse_sound_trigger(payload: bytes) -> GoGesture | None:
    """Decode the SoundTrigger carrier (envelope field 30) into a GoGesture."""
    sub = _first_field(parse_fields(payload), int(E.EnvelopeField.SOUND_TRIGGER))
    if not isinstance(sub, (bytes, bytearray)):
        return None
    event = _first_field(parse_fields(bytes(sub)), int(SoundTriggerField.EVENT))
    if event == SoundEventType.SINGLE_CLICK:
        return GoGesture.CLICK
    if event == SoundEventType.LONG_PRESS:
        return GoGesture.LONG_PRESS
    return None


# TouchActionType -> GoGesture. SINGLE_CLICK(0) and the directionless SLIDE(3)
# are absent on purpose: 0 is omitted on the wire (see TouchActionType) and a
# bare slide carries no direction to act on, so both decode to None.
_TOUCH_TO_GESTURE: dict[int, GoGesture] = {
    int(TouchActionType.TOUCH_DOUBLE_CLICK): GoGesture.DOUBLE_CLICK,
    int(TouchActionType.TOUCH_TRIPLE): GoGesture.TRIPLE,
    int(TouchActionType.SWIPE_X_ADD): GoGesture.SWIPE_FWD,
    int(TouchActionType.SWIPE_X_MINUS): GoGesture.SWIPE_BACK,
    int(TouchActionType.SWIPE_Y_ADD): GoGesture.SWIPE_UP,
    int(TouchActionType.SWIPE_Y_MINUS): GoGesture.SWIPE_DOWN,
    int(TouchActionType.PRESS_AND_HOLD): GoGesture.LONG_PRESS,
}


def parse_touch_gesture(payload: bytes) -> GoGesture | None:
    """Decode the temple touchpad carrier (envelope field 24) into a GoGesture."""
    sub = _first_field(parse_fields(payload), int(E.EnvelopeField.TOUCH))
    if not isinstance(sub, (bytes, bytearray)):
        return None
    action = _first_field(parse_fields(bytes(sub)), int(TpCommandField.ACTION_GESTURE))
    if action is None:
        # A temple single click is TOUCH_SINGLE_CLICK=0, the proto3 default, so
        # the field is omitted: nothing to act on here (sound + ring carry it).
        return None
    return _TOUCH_TO_GESTURE.get(int(action))


def parse_ring_gesture(payload: bytes) -> GoGesture | None:
    """Decode the ring's BleCentral carrier (envelope field 32) into a GoGesture.

    Reuses ``parse_ble_central`` + ``go_key_gesture`` for the GO-key click/long,
    and additionally surfaces the ring's touch slides as RING_PREV / RING_NEXT so
    the ring can drive slide changes (``go_key_gesture`` discards those).
    """
    parsed = parse_ble_central(payload)
    ring_code = go_key_gesture(parsed)
    if ring_code == E.RingKeyCode.GO_CLICK:
        return GoGesture.CLICK
    if ring_code == E.RingKeyCode.GO_LONG_PRESS:
        return GoGesture.LONG_PRESS
    if parsed and "key" in parsed:
        key_code = parsed["key"]["key_code"]
        if key_code == E.RingKeyCode.TOUCH_SLIDE_LEFT:
            return GoGesture.RING_PREV
        if key_code == E.RingKeyCode.TOUCH_SLIDE_RIGHT:
            return GoGesture.RING_NEXT
    return None


# Applied to every frame in carrier-priority order. Exactly one normally matches
# a given envelope (each carrier is a distinct envelope field number).
_DECODERS: tuple[tuple[str, Callable[[bytes], GoGesture | None]], ...] = (
    ("sound", parse_sound_trigger),
    ("ring", parse_ring_gesture),
    ("touch", parse_touch_gesture),
)


def _iter_batch(frames: FrameBatch) -> Iterator[Frame]:
    """Yield Frame objects from a batch of Frames, raw frame bytes, or one blob."""
    if isinstance(frames, (bytes, bytearray)):
        yield from iter_frames(bytes(frames))
        return
    for item in frames:
        if isinstance(item, Frame):
            yield item
        elif isinstance(item, (bytes, bytearray)):
            try:
                yield parse_frame(bytes(item))
            except ValueError:
                continue


def classify_go_key(frames: FrameBatch) -> list[Observation]:
    """Decode every frame in a batch into an ordered list of raw observations.

    A single ``recv_frames`` batch can carry several independent physical actions
    plus the mirrored carriers of one action, so every decodable frame becomes
    its own observation and the batch order is preserved: collapsing mirrors is
    the normalizer's job, not this one's. Only single-fragment, CRC-ok frames are
    considered; fragmented or corrupt frames are skipped.
    """
    observations: list[Observation] = []
    seq = 0
    for frame in _iter_batch(frames):
        if frame.total_packets != 1 or not frame.crc_ok:
            continue
        for carrier, decode in _DECODERS:
            gesture = decode(frame.payload)
            if gesture is not None:
                observations.append(Observation(carrier, gesture, seq))
                seq += 1
    return observations


# Carriers of one physical press agree on click-vs-long, so within a mirror
# window the emitted gesture value is the same whichever carrier we read: the
# sound > ring > touch priority only names the canonical source, it never changes
# the value. So the first observation of a cluster emits and later mirrors are
# suppressed. Distinct actions (a different gesture, or the same gesture on a
# carrier that already fired, or one arriving after the window) each start a new
# cluster and each emit.
MIRROR_WINDOW_S = 0.6


@dataclass
class _Cluster:
    gesture: GoGesture
    started_at: float
    carriers: set[str] = field(default_factory=set)


class GoKeyNormalizer:
    """Collapses cross-carrier mirrors of one physical press into one gesture.

    Stateful across ``feed`` calls so a press whose mirrors straddle two receive
    batches still dedups. The clock is injected (defaults to ``time.monotonic``)
    so tests can drive the mirror window deterministically.
    """

    def __init__(
        self, *, window_s: float = MIRROR_WINDOW_S, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._window_s = window_s
        self._clock = clock
        self._clusters: list[_Cluster] = []

    def feed(self, observations: list[Observation]) -> list[GoGesture]:
        """Return the deduped gestures for this batch (zero or more)."""
        now = self._clock()
        self._clusters = [c for c in self._clusters if now - c.started_at <= self._window_s]
        emitted: list[GoGesture] = []
        for obs in observations:
            if self._absorb_as_mirror(obs, now):
                continue
            emitted.append(obs.gesture)
            self._clusters.append(_Cluster(obs.gesture, now, {obs.carrier}))
        return emitted

    def _absorb_as_mirror(self, obs: Observation, now: float) -> bool:
        # Newest cluster first so a rapid repeat attaches its own mirrors to the
        # latest press, not an older one of the same gesture.
        for cluster in reversed(self._clusters):
            if now - cluster.started_at > self._window_s:
                continue
            if cluster.gesture != obs.gesture:
                continue
            if obs.carrier in cluster.carriers:
                # Same carrier firing the same gesture again is a distinct press,
                # not a mirror, so let it start a fresh cluster and emit.
                continue
            cluster.carriers.add(obs.carrier)
            return True
        return False
