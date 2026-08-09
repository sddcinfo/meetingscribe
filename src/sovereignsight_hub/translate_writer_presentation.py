"""Presentation-mode state machine for the GO3 lens writer.

Split out of ``translate_writer.py`` to keep that module under the file-size
ceiling. ``PresentationWriterMixin`` is mixed into ``InmoTranslateWriter``, so
every ``self`` here IS that writer: the mixin drives the same send lock,
session, reconnect/poison path, and health counters as ``send`` (all documented
on ``InmoTranslateWriter``). The one difference is what it renders. Presentation
mode holds ONE in-progress ``translation_text`` block: sending it in both-mode
(``ALL_DISPLAY``) with ``is_finished=False`` puts the note in the dim top slot
and the live translation in the bright bottom slot, and every subsequent
``is_finished=False`` send REPLACES that block in place (no accumulation on the
lens). A finished (``is_finished=True``) send instead reverts the lens to its
idle prompt, so the block is finalized only on exit.
"""

from __future__ import annotations

import contextlib
import logging

from .lens_text import bound_lens_text
from .models import DisplayLine, SendOutcome

logger = logging.getLogger(__name__)


class PresentationWriterMixin:
    """Enter/revise/exit the held presentation block on the lens.

    Assumes the ``InmoTranslateWriter`` surface it is mixed into: ``_lock``,
    ``_session``, ``_reconnect``, ``_write_once``, ``_outcome``,
    ``_translation_setting_payload``, ``configure_display``, ``role``,
    ``target_language``, the ``sends_ok``/``sends_dropped``/``reconnects``
    counters, and the presentation fields seeded in ``__init__``
    (``_presentation_active``, ``_presentation_seq``).
    """

    @property
    def presentation_active(self) -> bool:
        """True while a presentation block is held on the lens (revised in place).

        Read-only: ``enter_presentation`` / ``exit_presentation`` own the flag. A
        reconnect and the capture path key off this so a session rebuilt
        mid-presentation stays in the 2+2 ``ALL_DISPLAY`` layout.
        """
        return self._presentation_active

    def _presentation_setting_payload(self) -> bytes:
        """The BOTH-mode ``ALL_DISPLAY`` translation setting the layout needs.

        Presentation always shows the note (dim top) + the live translation
        (bright bottom), so it forces ``ALL_DISPLAY`` regardless of the current
        single-language display filter.
        """
        from inmo_go3.core import enums

        return self._translation_setting_payload(enums.GlassesCaptions.ALL_DISPLAY)

    async def enter_presentation(self) -> None:
        """Switch the lens into presentation mode and hold an empty block.

        Idempotent: a second call while active just re-asserts the setting. Sets
        the flag BEFORE any reconnect so a freshly built session already carries
        the presentation setting (see ``_bring_up_session``) and is never issued
        it twice.
        """
        async with self._lock:
            # Entry does NOT snapshot or force _display_mode: presentation always
            # renders in ALL_DISPLAY via its own setting payload, and _display_mode
            # keeps tracking the operator's live caption filter throughout (so a
            # mode change mid-presentation survives exit, per the plan).
            self._presentation_active = True
            # Fresh block on the lens: drop the caption dedupe state so the first
            # presentation block always writes.
            self._last_sent_columns = None
            self._lens_has_line = False
            if self._session is None:
                # A reconnect brings the session up already configured for
                # presentation (the flag is set above), so do NOT reissue here.
                if not await self._reconnect():
                    logger.warning(
                        "ch5 session down; enter_presentation could not assert the setting"
                    )
                return
            # Existing session: reissue so it switches into the 2+2 layout now. A
            # wedge here poisons the session; the next send_presentation_block
            # reconnects into presentation config, so no retry is needed here.
            if self.configure_display:
                await self._write_once(self._presentation_setting_payload())

    def _presentation_line(self, note: str, translation: str) -> DisplayLine:
        """A synthetic ``DisplayLine`` carrying the bounded block text + a stable seq.

        A presentation block has no upstream event, so there is no wire ``seq`` to
        carry. We stamp a monotonic internal counter instead so the capture /
        quality path still has a stable identity to associate a screenshot with,
        and so two revisions of the same slide are distinguishable.
        """
        return DisplayLine(
            segment_id="presentation",
            revision=self._presentation_seq,
            original=note,
            translation=translation,
            target_language=self.target_language,
            seq=self._presentation_seq,
        )

    async def send_presentation_block(self, note: str, translation: str) -> SendOutcome:
        """Revise the held block to ``(note, translation)``, bounded to the lens slot.

        Mirrors ``send``'s reconnect-once/retry-once shape and its
        ``sends_ok``/``sends_dropped``/``reconnects`` accounting, but sends an
        ``is_finished=False`` both-mode block that REPLACES the prior one in
        place. Deliberately does NOT dedupe against ``_last_sent_columns``: a note
        refresh with identical text after a slide-change re-render must still
        re-assert the block, and since each send replaces rather than restacks,
        there is no duplication to suppress.
        """
        from inmo_go3.core import enums, messages

        role = (
            enums.TranslationRole.GLASSES if self.role == "glasses" else enums.TranslationRole.PHONE
        )
        top = bound_lens_text(note)
        bottom = bound_lens_text(translation)
        payload = messages.translation_text(top, bottom, role=role, is_finished=False)
        async with self._lock:
            self._presentation_seq += 1
            line = self._presentation_line(top, bottom)
            if self._session is None and not await self._reconnect():
                self.sends_dropped += 1
                logger.warning("ch5 session down and reconnect failed; dropping presentation block")
                return self._outcome(line, False)
            if await self._write_once(payload):
                self.sends_ok += 1
                return self._outcome(line, True)
            if not await self._reconnect():
                self.sends_dropped += 1
                logger.warning("ch5 reconnect failed after wedge; dropping presentation block")
                return self._outcome(line, False)
            if await self._write_once(payload):
                self.sends_ok += 1
                self.reconnects += 1
                return self._outcome(line, True)
            self.sends_dropped += 1
            logger.warning(
                "ch5 write wedged again on fresh session; dropping presentation block after one retry"
            )
            return self._outcome(line, False)

    async def exit_presentation(self) -> None:
        """Leave presentation mode; finalize the block and restore normal captions.

        Best-effort and bounded: this runs on shutdown / meeting-stop, so a write
        failure must never raise. A finalizing ``is_finished=True`` send drops the
        lens out of the in-progress block back to its idle prompt; the caption
        setting is re-armed so the next normal ``send`` reissues the CURRENT
        display mode (which may have been changed live during presentation, and is
        kept, not reverted). The flag is cleared no matter what.
        """
        async with self._lock:
            if not self._presentation_active:
                return
            if self.configure_display and self._session is not None:
                from inmo_go3.core import enums, messages

                role = (
                    enums.TranslationRole.GLASSES
                    if self.role == "glasses"
                    else enums.TranslationRole.PHONE
                )
                # suppress: _write_once already swallows a wedge (poison + False),
                # but a builder/import fault must not escape exit either.
                with contextlib.suppress(Exception):
                    await self._write_once(
                        messages.translation_text("", "", role=role, is_finished=True)
                    )
            # Re-arm the caption setting so the next normal send reissues the
            # current mode's setting (the device is in ALL_DISPLAY now), and clear
            # dedupe so it writes even if its text matches the last presentation
            # block.
            self._setting_dirty = True
            self._last_sent_columns = None
            self._lens_has_line = False
            self._presentation_active = False
