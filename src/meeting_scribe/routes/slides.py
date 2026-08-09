"""Slide deck upload, rendering, and viewer endpoints.

The slides feature pipes a PPTX through render → translate → PNG
on disk, then streams the resulting images to the popout viewer +
admin UI. Nine endpoints in this module:

* ``/slides/upload`` - accepts PPTX, kicks off the SlideJobRunner
  pipeline, returns a deck_id immediately (translation continues
  in the background).
* ``/decks`` (GET) + ``/decks/active`` (PUT) - multi-deck switch
  surface; broadcasts ``slide_deck_changed`` so popout viewers
  flip without manual reload.
* ``/slides`` (GET) - deck metadata, including ``current_slide_index``
  read from this meeting's own slide state.
* ``/slides/source.pptx``, ``/slides/original.pdf``, and
  ``/slides/translated.pdf`` - file exports of the source PPTX,
  the lossless original-deck PDF, and the lossless translated-deck
  PDF (404s for monolingual decks).
* ``/slides/{index}/original`` and ``/slides/{index}/translated``
  - per-slide PNG streams.
* ``/slides/current`` (PUT) - set the active slide index and
  broadcast ``slide_change`` to all viewers.

The terminal-log endpoint also lives here because it sits between
the slides routes in the original server.py and shares the same
admin gate; moving it later in its own commit would just make the
diff bigger without making the file more cohesive.

All write/upload routes use ``_require_admin_or_raise`` (HTTPException
fail-fast); the per-meeting terminal log uses
``_require_admin_response`` for explicit-403 semantics.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import fastapi
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from meeting_scribe.runtime import state
from meeting_scribe.server_support.admin_guard import (
    _require_admin_or_raise,
    _require_admin_response,
)
from meeting_scribe.server_support.broadcast import _broadcast_json
from meeting_scribe.server_support.safe_paths import _safe_meeting_dir
from meeting_scribe.slides.convert import extract_notes_from_pptx

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/api/meetings/{meeting_id}/slides/upload")
async def upload_slides(meeting_id: str, request: fastapi.Request):
    """Upload a PPTX file for slide translation.

    Triggers the full pipeline: validate -> render -> extract -> translate
    -> reinsert -> render translated. Original slides are viewable as soon
    as the rendering stage completes.
    """
    _require_admin_or_raise(request)

    if not state.slides_enabled or state.slide_job_runner is None:
        return JSONResponse(
            {"error": "Slide processing unavailable (worker container not found)"},
            status_code=503,
        )

    form = await request.form()
    upload = form.get("file")
    if upload is None or isinstance(upload, str):
        return JSONResponse({"error": "No file uploaded"}, status_code=400)

    contents = await upload.read()
    upload_filename = getattr(upload, "filename", None) or ""
    logger.info(
        "Slide upload: %d bytes filename=%r",
        len(contents),
        upload_filename,
    )

    # Default to THIS MEETING's language pair (so a Dutch meeting doesn't
    # silently get the global ja↔en pair). Fall back to the global default
    # only if the meeting's meta is unreadable. Explicit form overrides win
    # and bypass auto-detection - useful when the detector misclassifies
    # (e.g. a Japanese deck dominated by English brand names).
    meeting_source = ""
    meeting_target = ""
    meeting_monolingual = False
    try:
        _meta = state.storage._read_meta(meeting_id)
        if _meta and _meta.language_pair:
            if _meta.is_monolingual:
                meeting_source = _meta.language_pair[0]
                meeting_target = ""  # no target for monolingual decks
                meeting_monolingual = True
            elif len(_meta.language_pair) == 2:
                meeting_source, meeting_target = _meta.language_pair[0], _meta.language_pair[1]
    except Exception:
        pass
    if not meeting_monolingual and not (meeting_source and meeting_target):
        # Fall back to the process-wide default. Only reached for decks
        # uploaded against a meeting whose meta is unreadable.
        parts = [p.strip() for p in state.config.default_language_pair.split(",")]
        if len(parts) == 1:
            meeting_source = parts[0]
            meeting_target = ""
            meeting_monolingual = True
        elif len(parts) >= 2:
            meeting_source, meeting_target = parts[0], parts[1]
    _src = form.get("source_lang") or ""
    _tgt = form.get("target_lang") or ""
    source_lang = (_src if isinstance(_src, str) else "").strip() or meeting_source
    target_lang = (_tgt if isinstance(_tgt, str) else "").strip() or meeting_target
    explicit_override = bool(form.get("source_lang") and form.get("target_lang"))

    if explicit_override:
        # An explicit target override wins over the meeting's monolingual
        # default - the operator is asking for a specific translation.
        meeting_monolingual = False
        logger.info(
            "Slide upload: explicit language override %s→%s",
            source_lang,
            target_lang,
        )

    deck_id = await state.slide_job_runner.start_job(
        meeting_id,
        contents,
        source_lang,
        target_lang,
        skip_language_detection=explicit_override,
        upload_filename=upload_filename,
        monolingual=meeting_monolingual,
    )

    return JSONResponse({"deck_id": deck_id, "status": "processing"})


@router.get("/api/meetings/{meeting_id}/decks")
async def list_meeting_decks(meeting_id: str):
    """List every slide deck on disk for a meeting (newest first).

    Each deck entry includes its meta + a `is_active` flag. Used by the
    popout's deck switcher so the user can flip between multiple
    uploaded decks during a meeting OR review past decks afterwards.
    """
    if state.slide_job_runner is None:
        return JSONResponse({"error": "Slides not enabled"}, status_code=503)
    return JSONResponse(
        {
            "meeting_id": meeting_id,
            "decks": state.slide_job_runner.list_decks(meeting_id),
        }
    )


@router.put("/api/meetings/{meeting_id}/decks/active")
async def set_active_meeting_deck(meeting_id: str, request: fastapi.Request):
    """Switch the active deck for a meeting. Body: ``{"deck_id": "..."}``.

    Broadcasts ``slide_deck_changed`` so connected viewers swap to the
    chosen deck without a manual reload. Works on both live and past
    meetings - past meeting "switching" just changes which deck the
    UI/endpoints serve next.
    """
    if state.slide_job_runner is None:
        return JSONResponse({"error": "Slides not enabled"}, status_code=503)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
    deck_id = (body or {}).get("deck_id", "").strip() if isinstance(body, dict) else ""
    if not deck_id:
        return JSONResponse({"error": "Missing deck_id"}, status_code=400)
    meta = await state.slide_job_runner.set_active_deck(meeting_id, deck_id)
    if meta is None:
        return JSONResponse({"error": "Deck not found"}, status_code=404)
    return JSONResponse({"meeting_id": meeting_id, "deck_id": deck_id, "meta": meta})


@router.get("/api/meetings/{meeting_id}/slides")
async def get_slides_metadata(meeting_id: str):
    """Get deck metadata for any meeting that has slides on disk.

    Works for both the live meeting and past completed meetings (slides
    are part of the meeting record, not just live state). The
    ``current_slide_index`` field comes from this meeting's own slide
    state, so the live meeting resumes at its cursor while a past
    meeting (no in-memory state, or after a restart) reports 0.
    """
    if state.slide_job_runner is None:
        return JSONResponse({"error": "Slides not enabled"}, status_code=503)

    # Read deck meta directly from disk for THIS specific meeting. The cursor
    # comes from this meeting's own in-memory slide state (0 for a past meeting
    # or after a restart), so a live meeting resumes where the presenter left
    # off while a past meeting is never affected by the live one.
    meta = state.slide_job_runner.get_meeting_deck_meta(meeting_id)
    if meta is None:
        return JSONResponse({"error": "No deck for this meeting"}, status_code=404)

    snapshot = state.slide_job_runner.get_slide_state(meeting_id)
    meta["current_slide_index"] = snapshot["current_slide_index"]
    return JSONResponse(meta)


@router.get("/api/meetings/{meeting_id}/slides/notes")
async def get_slide_notes(meeting_id: str, request: fastapi.Request):
    """Speaker-notes per slide.

    Response shape (always 200 when the deck exists):
        {
          "notes": ["intro note", "", "third note"],   # one string per slide
          "deck_has_any_notes": bool,                   # at least one non-blank
          "meeting_id": "...", "deck_id": "...",        # identity for the consumer
          "slide_state_version": int,                   # current per-meeting version
          "error": "<class>: <message>"                 # only on extraction failure
        }

    Admin-only: speaker notes are the presenter's private crib, so a guest
    view of the deck must never carry them. Gated the same way the sibling
    terminal-log route is (``_require_admin_response``); the rendered-slide
    routes stay guest-viewable because they carry no notes.

    503 if slides are disabled; 404 if there is no deck for this
    meeting. Legacy decks lacking ``slide_notes.json`` trigger a
    deduped, off-thread re-extraction; the route returns the empty
    placeholder immediately and the next ``slide_notes_ready`` WS
    event (broadcast from the background task) prompts the admin
    slide bar to re-fetch.
    """
    import json as _json

    blocked = _require_admin_response(request)
    if blocked is not None:
        return blocked

    if state.slide_job_runner is None:
        return JSONResponse({"error": "Slides not enabled"}, status_code=503)
    meta = state.slide_job_runner.get_meeting_deck_meta(meeting_id)
    if meta is None:
        return JSONResponse({"error": "No deck for this meeting"}, status_code=404)
    deck_id = meta.get("deck_id")
    if not deck_id:
        return JSONResponse({"error": "Deck has no id"}, status_code=404)
    # Identity + current version so a fresh consumer keys the notes to the
    # right deck/cursor generation and can discard a stale, out-of-order fetch.
    slide_state_version = state.slide_job_runner.get_slide_state(meeting_id)["slide_state_version"]
    # _deck_dir is private but the only canonical path-builder; using
    # it here keeps us in lockstep with the rest of the routes that
    # read deck files.
    deck_dir = state.slide_job_runner._deck_dir(meeting_id, deck_id)
    notes_path = deck_dir / "slide_notes.json"
    total = int(meta.get("total_slides", 0))

    if not notes_path.exists():
        # Legacy decks parsed before structured notes extraction. Try
        # to self-heal in the background: extract notes from the stored
        # source pptx, write the file, broadcast slide_notes_ready so
        # the admin re-fetches. Guard with a per-deck in-flight set on
        # the slide_job_runner so concurrent requests / refreshes don't
        # spawn duplicate CPU-bound jobs against the same upload.
        upload_path = deck_dir / "_upload.pptx"
        runner = state.slide_job_runner
        inflight: set[str] = getattr(runner, "_notes_reextract_inflight", None)
        if inflight is None:
            inflight = set()
            runner._notes_reextract_inflight = inflight
        if upload_path.exists() and deck_id not in inflight:
            inflight.add(deck_id)

            async def _reextract_and_broadcast(
                _deck_dir: Path = deck_dir,
                _upload: Path = upload_path,
                _meeting: str = meeting_id,
                _deck: str = deck_id,
            ) -> None:
                try:
                    notes_list = await asyncio.to_thread(extract_notes_from_pptx, _upload)
                    any_notes = any(n.strip() for n in notes_list)
                    payload = {"notes": notes_list, "deck_has_any_notes": any_notes}
                except Exception as exc:
                    payload = {
                        "notes": [],
                        "deck_has_any_notes": False,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                try:
                    (_deck_dir / "slide_notes.json").write_text(
                        _json.dumps(payload, ensure_ascii=False, indent=2)
                    )
                except Exception:
                    pass
                try:
                    await _broadcast_json(
                        {
                            "type": "slide_notes_ready",
                            "meeting_id": _meeting,
                            "deck_id": _deck,
                            "deck_has_any_notes": payload.get("deck_has_any_notes", False),
                            "error": payload.get("error"),
                        }
                    )
                except Exception:
                    pass
                finally:
                    inflight.discard(_deck)

            asyncio.create_task(_reextract_and_broadcast())
        return JSONResponse(
            {
                "notes": [""] * total,
                "deck_has_any_notes": False,
                "meeting_id": meeting_id,
                "deck_id": deck_id,
                "slide_state_version": slide_state_version,
            }
        )

    try:
        data = _json.loads(notes_path.read_text())
    except Exception:
        return JSONResponse({"error": "Notes file unreadable"}, status_code=500)
    # Normalise pre-contract files (legacy: just `{"notes": [...]}`).
    if "deck_has_any_notes" not in data:
        notes_list = data.get("notes") or []
        data["deck_has_any_notes"] = any(isinstance(n, str) and n.strip() for n in notes_list)
    data["meeting_id"] = meeting_id
    data["deck_id"] = deck_id
    data["slide_state_version"] = slide_state_version
    return JSONResponse(data)


@router.get("/api/meetings/{meeting_id}/terminal-log")
async def get_terminal_log(meeting_id: str, request: fastapi.Request):
    """Serve the embedded-terminal output log for a past or current meeting.

    The file is tee'd directly from the PTY, so it contains both inputs
    (echoed by the shell) and outputs, with ANSI escape sequences
    preserved. Gated the same way the live terminal is: admin cookie
    required on the admin LAN; guest scope is rejected outright.
    """
    blocked = _require_admin_response(request)
    if blocked is not None:
        return blocked
    meeting_dir = _safe_meeting_dir(meeting_id)
    if meeting_dir is None:
        return JSONResponse({"error": "invalid meeting_id"}, status_code=400)
    log_path = meeting_dir / "terminal.log"
    if not log_path.exists():
        return JSONResponse({"error": "no terminal log for this meeting"}, status_code=404)
    from starlette.responses import FileResponse

    return FileResponse(log_path, media_type="text/plain; charset=utf-8")


@router.get("/api/meetings/{meeting_id}/slides/original.pdf")
async def get_slides_original_pdf(meeting_id: str):
    """Serve the original slides as a PDF (works for past meetings too)."""
    if state.slide_job_runner is None:
        return JSONResponse({"error": "Slides not enabled"}, status_code=503)

    pdf_path = state.slide_job_runner.get_original_pdf_path(meeting_id)
    if pdf_path is None:
        return JSONResponse({"error": "PDF not yet rendered or no deck"}, status_code=404)

    from starlette.responses import FileResponse

    # The path comes from get_*_path(meeting_id), which resolves through
    # meeting_root()'s single-segment traversal guard (runtime/ephemeral.py;
    # covered by test_slide_getters_404_on_traversal_id), so the {meeting_id}
    # route param cannot escape the meetings tree. semgrep cannot see that
    # interprocedural validation.
    return FileResponse(  # nosemgrep: py-path-injection-route-param
        pdf_path, media_type="application/pdf"
    )


@router.get("/api/meetings/{meeting_id}/slides/source.pptx")
async def get_slides_source_pptx(meeting_id: str, request: fastapi.Request):
    """Serve the original PPTX (works for past meetings too).

    Admin-only: the source ``.pptx`` embeds the presenter's speaker notes, so
    it is gated exactly like ``/slides/notes`` (``_require_admin_response``). A
    guest can still view the RENDERED original PDF / PNGs, which carry no notes.
    """
    blocked = _require_admin_response(request)
    if blocked is not None:
        return blocked

    if state.slide_job_runner is None:
        return JSONResponse({"error": "Slides not enabled"}, status_code=503)

    pptx_path = state.slide_job_runner.get_source_pptx_path(meeting_id)
    if pptx_path is None:
        return JSONResponse({"error": "Source PPTX not found"}, status_code=404)

    from starlette.responses import FileResponse

    # pptx_path is validated via meeting_root()'s traversal guard (see the
    # get_slides_original_pdf note above); semgrep can't follow the getter.
    return FileResponse(  # nosemgrep: py-path-injection-route-param
        pptx_path,
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        filename="presentation.pptx",
    )


@router.api_route(
    "/api/meetings/{meeting_id}/slides/translated.pdf",
    methods=["GET", "HEAD"],
)
async def get_slides_translated_pdf(meeting_id: str):
    """Serve the lossless PDF render of the translated deck. 404s for
    monolingual decks or when the post-express bulk render hasn't
    completed yet.

    Accepts both GET and HEAD - the slide-assets modal probes with
    HEAD to enable/disable the "Open" button; without an explicit
    HEAD handler FastAPI would 405 the probe and show
    "Not available right now (HTTP 405)" even when the PDF exists.
    """
    if state.slide_job_runner is None:
        return JSONResponse({"error": "Slides not enabled"}, status_code=503)

    pdf_path = state.slide_job_runner.get_translated_pdf_path(meeting_id)
    if pdf_path is None:
        return JSONResponse({"error": "Translated PDF not found"}, status_code=404)

    from starlette.responses import FileResponse

    return FileResponse(pdf_path, media_type="application/pdf")


@router.get("/api/meetings/{meeting_id}/slides/{index}/original")
async def get_slide_original(meeting_id: str, index: int):
    """Serve an original slide PNG. Works for both the live meeting AND
    past meetings (slides persist as part of the meeting record now)."""
    if state.slide_job_runner is None:
        return JSONResponse({"error": "Slides not enabled"}, status_code=503)

    if index < 0:
        return JSONResponse({"error": f"Invalid slide index {index}"}, status_code=422)

    path = state.slide_job_runner.get_slide_image_path(meeting_id, index, translated=False)
    if path is None:
        return JSONResponse({"error": "Slide not yet rendered or no deck"}, status_code=404)

    from starlette.responses import FileResponse

    # path validated via meeting_root()'s traversal guard (see get_slides_original_pdf).
    return FileResponse(path, media_type="image/png")  # nosemgrep: py-path-injection-route-param


@router.get("/api/meetings/{meeting_id}/slides/{index}/translated")
async def get_slide_translated(meeting_id: str, index: int):
    """Serve a translated slide PNG. Works for both the live meeting AND
    past meetings (slides persist as part of the meeting record now)."""
    if state.slide_job_runner is None:
        return JSONResponse({"error": "Slides not enabled"}, status_code=503)

    if index < 0:
        return JSONResponse({"error": f"Invalid slide index {index}"}, status_code=422)

    path = state.slide_job_runner.get_slide_image_path(meeting_id, index, translated=True)
    if path is None:
        return JSONResponse({"error": "Translation not yet ready or no deck"}, status_code=404)

    from starlette.responses import FileResponse

    # path validated via meeting_root()'s traversal guard (see get_slides_original_pdf).
    return FileResponse(path, media_type="image/png")  # nosemgrep: py-path-injection-route-param


@router.put("/api/meetings/{meeting_id}/slides/current")
async def set_current_slide(meeting_id: str, request: fastapi.Request):
    """Set the current slide index for THIS meeting and broadcast to viewers."""
    _require_admin_or_raise(request)

    if state.slide_job_runner is None:
        return JSONResponse({"error": "Slides not enabled"}, status_code=503)

    deck_id = state.slide_job_runner.get_meeting_deck_id(meeting_id)
    if deck_id is None:
        return JSONResponse({"error": "No active deck"}, status_code=404)

    body = await request.json()
    index = body.get("index")
    if index is None or not isinstance(index, int):
        return JSONResponse({"error": "Missing or invalid 'index'"}, status_code=400)

    ok, slide_state_version = state.slide_job_runner.advance_slide(meeting_id, index)
    if not ok:
        total = state.slide_job_runner.total_slides_for(meeting_id)
        return JSONResponse(
            {"error": f"Slide index {index} out of range (0-{total - 1})"},
            status_code=422,
        )

    # Carry meeting_id + deck_id + the post-mutation version so a consumer can
    # scope the cursor to the right meeting/deck and drop any out-of-order event.
    await _broadcast_json(
        {
            "type": "slide_change",
            "meeting_id": meeting_id,
            "deck_id": deck_id,
            "slide_index": index,
            "slide_state_version": slide_state_version,
        }
    )

    return JSONResponse({"ok": True, "slide_index": index})
