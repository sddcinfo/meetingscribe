// Meeting Scribe - Pop-out slide-viewer subsystem.
//
// Split out of `popout-spa-runtime.js` to keep every file under the
// per-file line budget. This module owns the entire slide surface:
// the viewer DOM + pane divider + resize handles, prev/next nav,
// pane-by-language alignment rendering, the deck switcher, slide-WS
// event handling, upload, and slide-state restore-on-reload.
//
// Shared mutable state lives on the `S` context object passed by the
// runtime so reads/writes are visible across the module boundary:
// * `S.mid` - current meeting id (also mutated by the
// runtime's reconnect / meeting_started /
// upload paths; threaded by reference here).
// * `S.slideViewerEl` - the cached viewer root (created lazily by
// `_ensureSlideViewer`); the runtime reads it
// to surface the slides panel root + to tear
// it down on meeting rollover.
// * `S.slideState` - `{ deckId, total, current, meetingId, … }`;
// reset by the runtime on meeting rollover.
//
// `installPopoutSlides(S)` wires everything up and publishes the
// cross-boundary callables back onto `S` (`S.ensureSlideViewer`,
// `S.autoSizeSlidePane`, `S.handleSlideWsEvent`, `S.showSlides`,
// `S.restoreSlideState`) for the runtime to call.

import { state } from "../state.js";
import { esc } from "../lib/escape.js";
import { _enc } from "../lib/meeting-url.js";
import {
  getLangA as _getLangA,
  getLangB as _getLangB,
  isMonolingual as _isMonolingual,
} from "../lib/lang-helpers.js";
import { showModal } from "./modal-system.js";
import { KEYS, slideIdxForDeck } from "../lib/storage-keys.js";

const API = '';

export function installPopoutSlides(S) {
      const slidesInput = document.getElementById('popout-slides-input');
      const slidesBtn = document.getElementById('popout-slides-btn');

      function _ensureSlideViewer() {
        if (S.slideViewerEl) return;
        S.slideViewerEl = document.createElement('div');
        S.slideViewerEl.className = 'popout-slides';
        // Monolingual meetings: only the original-slide pane is shown.
        // Class is applied once here (on the element that owns the
        // panes); CSS collapses the translated sub-pane.
        if (_isMonolingual()) S.slideViewerEl.classList.add('monolingual-slides');
        S.slideViewerEl.style.display = 'none';
        S.slideViewerEl.innerHTML = `
          <div class="sv-resize-handle" style="height:6px;cursor:ns-resize;background:linear-gradient(to bottom,#e8e6e1,#d0cec8);display:flex;align-items:center;justify-content:center;user-select:none" title="Drag to resize">
            <div style="width:40px;height:2px;background:#aaa;border-radius:1px"></div>
          </div>
          <div class="sv-slides" style="display:flex;gap:0;height:40vh;overflow:hidden">
            <div class="sv-pane" id="sv-orig-pane" style="flex:var(--sv-pane-a-flex,1);min-width:80px;align-items:stretch;justify-content:stretch;background:#fff;min-height:100px;overflow:hidden">
              <div id="sv-orig-container" style="flex:1;display:flex;align-items:center;justify-content:center;width:100%;overflow:hidden"></div>
            </div>
            <!-- Draggable divider between original and translated panes.
                 Drag horizontally to favour one side over the other (e.g.
                 enlarge the English pane while shrinking the Japanese
                 source). Ratio persists in localStorage as
                 popout_slide_pane_ratio. Double-click resets to 50/50. -->
            <div id="sv-pane-divider" class="sv-pane-divider"
                 style="width:6px;cursor:ew-resize;background:linear-gradient(to right,#e8e6e1,#d0cec8 50%,#e8e6e1);flex:0 0 6px;display:flex;align-items:center;justify-content:center;user-select:none"
                 title="Drag to resize · double-click to reset">
              <div style="width:2px;height:32px;background:#9a9aa2;border-radius:1px"></div>
            </div>
            <div class="sv-pane" id="sv-trans-pane" style="flex:var(--sv-pane-b-flex,1);min-width:80px;display:flex;align-items:center;justify-content:center;background:#1a1a1e;min-height:100px;position:relative">
              <img class="sv-img" id="sv-trans" style="max-width:100%;max-height:100%;object-fit:contain" alt="Translated">
              <!-- Initially hidden - flipped on by _renderSlide when a
                   translated slide load is in flight. With no deck the
                   layout's empty-state placeholder ("No slide deck
                   loaded") shows through cleanly instead. -->
              <div id="sv-trans-status" style="position:absolute;inset:0;display:none;align-items:center;justify-content:center;color:#9a9aa2;font-size:0.8rem;font-style:italic;background:#1a1a1e">Translating…</div>
            </div>
          </div>
          <div class="sv-nav" style="display:flex;align-items:center;justify-content:center;gap:1rem;padding:0.3rem;background:#fff;border-top:1px solid #e8e6e1">
            <!-- Deck switcher: hidden when there's only one deck. Populated
                 by _refreshDeckSwitcher() from /api/meetings/{id}/decks. -->
            <select id="sv-deck-picker" title="Switch slide deck" style="display:none;font-size:0.7rem;padding:0.15rem 0.3rem;border:1px solid #e8e6e1;border-radius:4px;background:#fff;cursor:pointer;max-width:18rem"></select>
            <button id="sv-prev" style="font-size:0.8rem;padding:0.2rem 0.5rem;border:1px solid #e8e6e1;border-radius:4px;background:#fff;cursor:pointer">\u25C0</button>
            <span id="sv-label" style="font-size:0.7rem;color:#6a6a72;font-weight:600;min-width:4rem;text-align:center"></span>
            <button id="sv-next" style="font-size:0.8rem;padding:0.2rem 0.5rem;border:1px solid #e8e6e1;border-radius:4px;background:#fff;cursor:pointer">\u25B6</button>
            <span id="sv-progress" style="font-size:0.65rem;color:#9a9aa2;font-style:italic"></span>
          </div>
        `;
        // If the popout layout registry is loaded, it will own placement.
        // Legacy fallback (main view, non-popout flows) keeps the old
        // after-main insertion.
        if (!window.PopoutPanelRegistry) {
          const main = document.querySelector('main') || document.querySelector('.transcript-grid') || document.body;
          if (main.nextSibling) {
            main.parentNode.insertBefore(S.slideViewerEl, main.nextSibling);
          } else {
            main.parentNode.appendChild(S.slideViewerEl);
          }
        }

        // Query INSIDE S.slideViewerEl, not the document - the popout
        // panel registry caches this element detached and only mounts
        // it later via _buildSlot. Document-scope lookups would return
        // null and crash with "Cannot read properties of null
        // (reading 'addEventListener')", which broke every layout that
        // includes a slides panel (translator, triple) the moment the
        // registry tried to ensure() it.
        S.slideViewerEl.querySelector('#sv-prev').addEventListener('click', () => _slideNav(-1));
        S.slideViewerEl.querySelector('#sv-next').addEventListener('click', () => _slideNav(1));

        // The right-pane image is created statically in the markup above
        // (sv-trans), so we attach the auto-size load listener here once.
        // The left-pane image is created lazily by _ensureOrigPng and gets
        // its listener attached at injection time. Whichever side loads
        // first triggers the resize.
        const transStaticImg = S.slideViewerEl.querySelector('#sv-trans');
        if (transStaticImg) transStaticImg.addEventListener('load', _autoSizeSlidePane);

        // Deck switcher - POST the chosen deck_id to switch the active
        // deck server-side. The server broadcasts slide_deck_changed
        // back to us (and any other connected viewer) so the popout
        // re-renders against the new deck.
        const deckPicker = S.slideViewerEl.querySelector('#sv-deck-picker');
        if (deckPicker) {
          deckPicker.addEventListener('change', async () => {
            const targetDeck = deckPicker.value;
            const smid = S.slideState.meetingId || S.mid;
            if (!targetDeck || !smid || targetDeck === S.slideState.deckId) return;
            try {
              await fetch(`${API}/api/meetings/${_enc(smid)}/decks/active`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ deck_id: targetDeck }),
              });
              // Server will broadcast slide_deck_changed → _showSlides
              // picks it up. No further work needed here.
            } catch {}
          });
        }

        // Pane divider - drag horizontally to favour one side over the
        // other (e.g. give the English translation more room than the
        // Japanese source). Persists to localStorage so the layout
        // survives a page reload. Double-click resets to 50/50.
        const paneDivider = S.slideViewerEl.querySelector('#sv-pane-divider');
        const slidesRow = S.slideViewerEl.querySelector('.sv-slides');
        if (paneDivider && slidesRow) {
          const savedRatio = parseFloat(localStorage.getItem(KEYS.popout.slidePaneRatio));
          if (Number.isFinite(savedRatio) && savedRatio > 0.05 && savedRatio < 0.95) {
            slidesRow.style.setProperty('--sv-pane-a-flex', String(savedRatio));
            slidesRow.style.setProperty('--sv-pane-b-flex', String(1 - savedRatio));
          }
          let dragStartX = 0, dragStartTotal = 0, dragStartA = 0;
          paneDivider.addEventListener('mousedown', (e) => {
            e.preventDefault();
            dragStartX = e.clientX;
            const rect = slidesRow.getBoundingClientRect();
            dragStartTotal = rect.width - paneDivider.offsetWidth;
            const aPane = S.slideViewerEl.querySelector('#sv-orig-pane');
            dragStartA = aPane ? aPane.getBoundingClientRect().width : dragStartTotal / 2;
            const onMove = (e2) => {
              const delta = e2.clientX - dragStartX;
              const newAWidth = Math.max(80, Math.min(dragStartTotal - 80, dragStartA + delta));
              const ratio = Math.max(0.05, Math.min(0.95, newAWidth / dragStartTotal));
              slidesRow.style.setProperty('--sv-pane-a-flex', String(ratio));
              slidesRow.style.setProperty('--sv-pane-b-flex', String(1 - ratio));
            };
            const onUp = () => {
              document.removeEventListener('mousemove', onMove);
              document.removeEventListener('mouseup', onUp);
              // Persist final ratio
              const aPane = S.slideViewerEl.querySelector('#sv-orig-pane');
              if (aPane) {
                const total = slidesRow.getBoundingClientRect().width - paneDivider.offsetWidth;
                if (total > 0) {
                  const finalRatio = aPane.getBoundingClientRect().width / total;
                  localStorage.setItem(KEYS.popout.slidePaneRatio, finalRatio.toFixed(3));
                }
              }
              // Re-fit slides to new pane widths.
              if (typeof _autoSizeSlidePane === 'function') _autoSizeSlidePane();
            };
            document.addEventListener('mousemove', onMove);
            document.addEventListener('mouseup', onUp);
          });
          paneDivider.addEventListener('dblclick', () => {
            slidesRow.style.removeProperty('--sv-pane-a-flex');
            slidesRow.style.removeProperty('--sv-pane-b-flex');
            localStorage.removeItem(KEYS.popout.slidePaneRatio);
            if (typeof _autoSizeSlidePane === 'function') _autoSizeSlidePane();
          });
        }

        // Resize handle - drag to adjust slide viewer height
        const resizeHandle = S.slideViewerEl.querySelector('.sv-resize-handle');
        const slidesContainer = S.slideViewerEl.querySelector('.sv-slides');
        if (resizeHandle && slidesContainer) {
          let startY = 0, startH = 0;
          resizeHandle.addEventListener('mousedown', (e) => {
            e.preventDefault();
            startY = e.clientY;
            startH = slidesContainer.offsetHeight;
            // Mark user-resized so the auto-size pass stops fighting the
            // user's preferred height. Stays set until they reload.
            slidesContainer.dataset.userResized = '1';
            const onMove = (e2) => {
              // Dragging UP = making slides taller (since slides are below transcript)
              const delta = startY - e2.clientY;
              const newH = Math.max(80, Math.min(window.innerHeight * 0.7, startH + delta));
              slidesContainer.style.maxHeight = newH + 'px';
              slidesContainer.style.height = newH + 'px';
            };
            const onUp = () => {
              document.removeEventListener('mousemove', onMove);
              document.removeEventListener('mouseup', onUp);
            };
            document.addEventListener('mousemove', onMove);
            document.addEventListener('mouseup', onUp);
          });
        }

        document.addEventListener('keydown', (e) => {
          if (!S.slideViewerEl || S.slideViewerEl.style.display === 'none') return;
          if (e.key === 'ArrowLeft') _slideNav(-1);
          else if (e.key === 'ArrowRight') _slideNav(1);
        });

        // Re-auto-size when the window changes (popout floating to PiP,
        // user resizes window, etc.). Debounced via rAF.
        let _resizeRaf = null;
        window.addEventListener('resize', () => {
          if (_resizeRaf) return;
          _resizeRaf = requestAnimationFrame(() => {
            _resizeRaf = null;
            _autoSizeSlidePane();
          });
        });
      }

      function _slideNav(delta) {
        const newIdx = S.slideState.current + delta;
        if (newIdx < 0 || newIdx >= S.slideState.total) return;
        S.slideState.current = newIdx;
        _renderSlide();
        // Persist locally so a reload / restart drops the user back on the
        // same slide (per deck - keyed by deck_id so a new upload doesn't
        // inherit a stale index).
        try {
          if (S.slideState.deckId) {
            localStorage.setItem(slideIdxForDeck(S.slideState.deckId), String(newIdx));
          }
        } catch {}
        // Broadcast to other viewers
        const navMid = S.slideState.meetingId || S.mid;
        fetch(`${API}/api/meetings/${_enc(navMid)}/slides/current`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ index: newIdx }),
        }).catch(() => {});
      }

      // The original side just renders the same PNG path as the translated
      // side - backend already renders 300 DPI from LibreOffice, the popout
      // owns the prev/next/keyboard nav, and there's no second toolbar to
      // fight with. OnlyOffice was previously layered on top as a "lossless
      // vector view" upgrade but it brought its own loading state, its own
      // chrome, and a "Download failed" overlay when the editor couldn't
      // reach source.pptx. Removed entirely - PNG-only is simpler + faster.

      function _renderSlide() {
        const bust = S.slideState.deckId ? `?d=${S.slideState.deckId}` : '';
        const smid = S.slideState.meetingId || S.mid;
        if (!smid) return;
        const transImg = document.getElementById('sv-trans');
        const transStatus = document.getElementById('sv-trans-status');
        const label = document.getElementById('sv-label');

        // Pane-by-language alignment: the LEFT pane is always lang A
        // (e.g. JA in a ja↔en meeting) and the RIGHT pane is always
        // lang B (e.g. EN). Whichever side the deck is in, that side
        // gets ``/original``; the OTHER side gets ``/translated``.
        // Falls back to "left=original, right=translated" when we
        // don't yet know the deck's source language.
        const langA = _getLangA();
        const langB = _getLangB();
        const deckSrc = (S.slideState.sourceLang || '').toLowerCase();
        const leftIsTranslated = !!(deckSrc && deckSrc === langB);
        const leftEndpoint = leftIsTranslated ? 'translated' : 'original';
        const rightEndpoint = leftIsTranslated ? 'original' : 'translated';

        _ensureOrigPng();
        const origImg = document.getElementById('sv-orig-img');
        // Race-tolerant src setter: on a fresh deck upload the first
        // _renderSlide() can fire before the server has finished
        // writing slide 0's PNG (slide_deck_changed lands ahead of
        // slide_partial_ready on the wire). Without an onerror retry
        // the broken-image just sits there until the operator clicks
        // Next → Prev to force another fetch - the exact
        // "first page doesn't show until I navigate and come back"
        // symptom. We retry the same index a few times with a small
        // backoff and a cache-buster so the browser doesn't keep
        // serving the cached 404. The slide_partial_ready handler
        // below is still the fast path when the WS event lands first.
        const expectedIdx = S.slideState.current;
        const expectedDeck = S.slideState.deckId;
        const _retrySlideImg = (img, idx, kind, attempt) => {
          if (!img) return;
          if (S.slideState.current !== idx || S.slideState.deckId !== expectedDeck) return;
          if (attempt > 8) return;
          const wait = Math.min(2000, 250 * 2 ** attempt);
          setTimeout(() => {
            if (S.slideState.current !== idx || S.slideState.deckId !== expectedDeck) return;
            img.src = `${API}/api/meetings/${_enc(smid)}/slides/${idx}/${kind}?d=${expectedDeck}&r=${attempt}-${Date.now()}`;
          }, wait);
        };
        if (origImg) {
          origImg.src = `${API}/api/meetings/${_enc(smid)}/slides/${S.slideState.current}/${leftEndpoint}${bust}`;
          origImg.alt = `Slide in ${langA?.toUpperCase() || 'A'}`;
          origImg.onerror = () => _retrySlideImg(origImg, expectedIdx, leftEndpoint, (origImg._retryN = (origImg._retryN || 0) + 1));
          origImg.onload = () => { origImg._retryN = 0; };
        }
        if (transImg) {
          transImg.src = `${API}/api/meetings/${_enc(smid)}/slides/${S.slideState.current}/${rightEndpoint}${bust}`;
          transImg.alt = `Slide in ${langB?.toUpperCase() || 'B'}`;
          transImg.onerror = () => {
            transImg.style.display = 'none';
            if (transStatus) transStatus.style.display = '';
            _retrySlideImg(transImg, expectedIdx, rightEndpoint, (transImg._retryN = (transImg._retryN || 0) + 1));
          };
          transImg.onload = () => {
            transImg._retryN = 0;
            transImg.style.display = '';
            if (transStatus) transStatus.style.display = 'none';
          };
        }
        if (label) label.textContent = `${S.slideState.current + 1} / ${S.slideState.total}`;
        document.getElementById('sv-prev').disabled = S.slideState.current <= 0;
        document.getElementById('sv-next').disabled = S.slideState.current >= S.slideState.total - 1;
      }

      function _ensureOrigPng() {
        // Idempotent - injects the PNG <img> into the original-side
        // container if it isn't already there. The img fills the container
        // via width/height 100% + object-fit contain.
        const container = document.getElementById('sv-orig-container');
        if (!container) return;
        if (container.querySelector('#sv-orig-img')) return; // already wired
        container.innerHTML = `<img id="sv-orig-img" style="width:100%;height:100%;max-width:100%;max-height:100%;object-fit:contain;display:block" alt="Original slide">`;
        // Once the slide image loads, size the entire slide pane to match
        // the slide aspect ratio so the slide fills the available width
        // exactly (no letterbox). Caps at 70vh so the transcript still
        // gets meaningful screen real estate.
        const img = container.querySelector('#sv-orig-img');
        if (img) img.addEventListener('load', _autoSizeSlidePane);
      }

      function _autoSizeSlidePane() {
        if (!S.slideViewerEl) return;
        const slidesEl = S.slideViewerEl.querySelector('.sv-slides');
        if (!slidesEl) return;
        // Use whichever pane has loaded an image first. Both render the
        // same slides so they share an aspect ratio. Originally we read
        // sv-orig-img exclusively, but with pane-by-language alignment
        // the LEFT pane sometimes shows the translated PNG (which arrives
        // ~5-15s later) - waiting for it left the pane stuck at the
        // initial 40vh until the second pane finally loaded.
        const left = document.getElementById('sv-orig-img');
        const right = document.getElementById('sv-trans');
        const refImg =
          (left && left.naturalWidth && left.naturalHeight) ? left :
          (right && right.naturalWidth && right.naturalHeight) ? right :
          null;
        if (!refImg) return;
        // Monolingual: a single pane claims the FULL container width,
        // and we let the slide grow taller (no translated pane is
        // competing for vertical space). Bilingual: each pane is
        // flex:1 so each gets ~half the width, capped tighter.
        const mono = S.slideViewerEl.classList.contains('monolingual-slides');
        const containerWidth = slidesEl.clientWidth || S.slideViewerEl.clientWidth;
        const paneWidth = mono ? containerWidth : (containerWidth - 2) / 2;
        if (paneWidth <= 0) return;
        const aspect = refImg.naturalWidth / refImg.naturalHeight;
        const targetH = Math.round(paneWidth / aspect);
        // Reserve vertical space for the popout header (~36px), the
        // slide nav bar below the image (~40px), and a transcript
        // strip at the top (~160px - two or three lines of compact
        // blocks, enough to read without squinting). Everything else
        // goes to the slide so it's as big as possible. Bilingual
        // stays capped at 70vh so the second transcript column still
        // has air.
        const RESERVE_MONO = 36 + 40 + 160;
        const maxH = mono
          ? Math.max(240, window.innerHeight - RESERVE_MONO)
          : Math.round(window.innerHeight * 0.70);
        const minH = 120;
        const finalH = Math.max(minH, Math.min(maxH, targetH));
        // Don't fight the user if they've manually resized via the drag handle.
        if (slidesEl.dataset.userResized === '1') return;
        slidesEl.style.height = finalH + 'px';
        slidesEl.style.maxHeight = finalH + 'px';
      }

      async function _refreshDeckSwitcher() {
        const picker = document.getElementById('sv-deck-picker');
        if (!picker) return;
        const smid = S.slideState.meetingId || S.mid;
        if (!smid) return;
        let decks = [];
        try {
          const r = await fetch(`${API}/api/meetings/${_enc(smid)}/decks`);
          if (!r.ok) return;
          const data = await r.json();
          decks = (data && data.decks) || [];
        } catch { return; }
        // Hide picker entirely when there's only one (or zero) decks -
        // no need to clutter the nav bar.
        if (decks.length < 2) {
          picker.style.display = 'none';
          picker.innerHTML = '';
          return;
        }
        picker.style.display = '';
        // Build options. Prefer a friendly label from saved meta filename
        // when present; fall back to "Deck N" + short hash.
        picker.innerHTML = decks.map((d, i) => {
          const label = d.upload_filename || `Deck ${decks.length - i}`;
          const slidesN = d.total_slides || '?';
          const cached = d.from_cache ? ' (cached)' : '';
          const stage = d.stage && d.stage !== 'complete' ? ` [${d.stage}]` : '';
          return `<option value="${d.deck_id}">${esc(label)} · ${slidesN} slides${stage}${cached}</option>`;
        }).join('');
        picker.value = S.slideState.deckId || decks[0].deck_id;
      }

      async function _showSlides(total, deckId, opts) {
        _ensureSlideViewer();
        // On a new upload, clear the container so the old deck's PNG
        // doesn't briefly flash before the new one's first paint.
        if (S.slideState.deckId !== deckId) {
          const container = document.getElementById('sv-orig-container');
          if (container) container.innerHTML = '';
        }
        const carriedMid = S.slideState.meetingId || S.mid;
        S.slideState = {
          deckId,
          total,
          current: (opts && opts.startIndex) || 0,
          meetingId: carriedMid,
          sourceLang: (opts && opts.sourceLang) || null,
          targetLang: (opts && opts.targetLang) || null,
        };
        S.slideViewerEl.style.display = '';
        if (slidesBtn) slidesBtn.classList.add('active-toggle');
        _refreshDeckSwitcher();
        // Notify the popout layout renderer so a preset that includes
        // slides can swap from "transcript fills" to "transcript + slides"
        // without a page reload. The renderer prunes unavailable panels
        // on every availability change (see popout-layout-render.js).
        try {
          window.dispatchEvent(new CustomEvent('popout-availability:change', {
            detail: { slides: true },
          }));
        } catch {}

        // Resolve deck source/target language BEFORE the first render.
        // Pane-by-language alignment (left=langA, right=langB) depends
        // on sourceLang to decide which side gets /original vs
        // /translated. Previously we rendered immediately with a null
        // source-lang fallback (left=original), then re-rendered on
        // backfill - causing a visible flip when the deck language
        // didn't match langA (e.g. English deck in a JA↔EN meeting:
        // user saw the EN slide on the "translated" side first, then
        // the JA slide "instantly" replaced it, while the EN slide
        // appeared on the "original" side only after the re-render -
        // perceived as "translated instant, original slow").
        if (!S.slideState.sourceLang) {
          const smid = S.slideState.meetingId || S.mid;
          if (smid) {
            try {
              const r = await fetch(`${API}/api/meetings/${_enc(smid)}/slides`);
              if (r.ok) {
                const meta = await r.json();
                if (meta && meta.deck_id === deckId) {
                  S.slideState.sourceLang = (meta.source_lang || '').toLowerCase() || null;
                  S.slideState.targetLang = (meta.target_lang || '').toLowerCase() || null;
                }
              }
            } catch {}
          }
        }
        _renderSlide();
      }

      function _handleSlideWsEvent(data) {
        if (data.type === 'slide_deck_changed') {
          _showSlides(data.total_slides, data.deck_id);
        } else if (data.type === 'slide_change') {
          S.slideState.current = data.slide_index;
          _renderSlide();
        } else if (data.type === 'slide_partial_ready') {
          // A single slide PNG just landed on disk. Pick the pane based
          // on the deck's source language (pane-by-language alignment),
          // not the kind blindly. The "original" PNG goes into whichever
          // pane corresponds to the deck's language; "translated" goes
          // into the other pane.
          if (data.deck_id !== S.slideState.deckId) return;
          if (data.index !== S.slideState.current) return;
          const smid = S.slideState.meetingId || S.mid;
          if (!smid) return;
          const cb = `?d=${S.slideState.deckId}&t=${Date.now()}`;
          const deckSrc = (S.slideState.sourceLang || '').toLowerCase();
          const langB = _getLangB();
          const leftIsTranslated = !!(deckSrc && deckSrc === langB);
          const targetIsLeft =
            (data.kind === 'original' && !leftIsTranslated) ||
            (data.kind === 'translated' && leftIsTranslated);

          if (targetIsLeft) {
            const origImg = document.getElementById('sv-orig-img');
            if (origImg) {
              origImg.src = `${API}/api/meetings/${_enc(smid)}/slides/${data.index}/${data.kind}${cb}`;
            }
          } else {
            const transImg = document.getElementById('sv-trans');
            const transStatus = document.getElementById('sv-trans-status');
            if (transImg) {
              transImg.src = `${API}/api/meetings/${_enc(smid)}/slides/${data.index}/${data.kind}${cb}`;
              transImg.onload = () => { transImg.style.display = ''; if (transStatus) transStatus.style.display = 'none'; };
            }
          }
        } else if (data.type === 'slide_job_progress') {
          // Track pipeline state so the in-pane spinner can show what's
          // actually happening to THIS slide rather than a static
          // "Translating...". The footer progress strip still shows the
          // overall stage in the original raw form.
          const progress = document.getElementById('sv-progress');
          if (progress) {
            if (data.stage === 'complete') {
              progress.textContent = '';
              _renderSlide(); // reload to pick up translated version
            } else {
              progress.textContent = `${data.stage.replace(/_/g, ' ')}${data.progress ? ' (' + data.progress + ')' : ''}`;
            }
          }
          // Tag the deck-level pipeline state on S.slideState so the spinner
          // copy can reflect "translating slide X of N" → "rendering slide
          // X of N" → ready, instead of indefinite "Translating...".
          S.slideState.pipelineStage = data.stage;
          S.slideState.pipelineProgress = data.progress || null;
          _updateTransSpinnerText();
        }
      }

      function _updateTransSpinnerText() {
        // Monolingual meetings don't have a translated pane - the whole
        // right side of the slide viewer is collapsed via CSS. Skip the
        // spinner copy entirely so we don't narrate a pipeline that
        // isn't running.
        if (_isMonolingual()) return;
        const status = document.getElementById('sv-trans-status');
        if (!status || status.style.display === 'none') return;
        const stage = S.slideState.pipelineStage || 'translating';
        const prog = S.slideState.pipelineProgress;
        let label = 'Translating…';
        if (stage === 'translating') {
          label = prog ? `Translating (${prog})…` : 'Translating…';
        } else if (stage === 'reinserting') {
          label = 'Inserting translations into slides…';
        } else if (stage === 'rendering_translated') {
          label = prog ? `Rendering translated slides (${prog})…` : 'Rendering translated slides…';
        } else if (stage === 'rendering_original') {
          label = prog ? `Preparing slides (${prog})…` : 'Preparing slides…';
        } else if (stage === 'complete') {
          label = 'Translated slide unavailable';
        }
        status.textContent = label;
      }

      // Slide-language override: persist selection so it sticks across reloads
      const slidesLangSel = document.getElementById('popout-slides-lang');
      if (slidesLangSel) {
        const savedLang = localStorage.getItem(KEYS.popout.slidesLang);
        if (savedLang) slidesLangSel.value = savedLang;
        slidesLangSel.addEventListener('change', () => {
          localStorage.setItem(KEYS.popout.slidesLang, slidesLangSel.value);
        });
      }

      if (slidesInput) {
        slidesInput.addEventListener('change', async (e) => {
          const file = e.target.files[0];
          if (!file) return;
          // Accept the full PowerPoint OOXML family - python-pptx + LibreOffice
          // both handle every variant the same way (template/slideshow/macro
          // bits don't change the underlying zip structure we extract from).
          const _validExt = /\.(pptx|potx|pptm|ppsx|ppsm)$/i;
          if (!_validExt.test(file.name)) { showModal(`<div class="modal-confirm-title">Invalid file</div><div class="modal-confirm-message">Supported PowerPoint formats: .pptx, .potx, .pptm, .ppsx, .ppsm</div><div class="modal-confirm-actions"><button class="modal-btn" data-modal-action="close">OK</button></div>`, 'confirm'); return; }
          if (file.size > 50 * 1024 * 1024) { showModal(`<div class="modal-confirm-title">File too large</div><div class="modal-confirm-message">Maximum file size is 50 MB.</div><div class="modal-confirm-actions"><button class="modal-btn" data-modal-action="close">OK</button></div>`, 'confirm'); return; }
          const formData = new FormData();
          formData.append('file', file);
          // If the user pinned a slide language pair, send it as an explicit
          // override so the backend skips auto-detection.
          const langChoice = slidesLangSel ? slidesLangSel.value : 'auto';
          if (langChoice && langChoice !== 'auto' && langChoice.includes(':')) {
            const [src, tgt] = langChoice.split(':');
            formData.append('source_lang', src);
            formData.append('target_lang', tgt);
          }
          const progressEl = document.getElementById('sv-progress');
          try {
            // Fetch current meeting ID at upload time (not from init-time mid)
            let uploadMid = S.mid;
            if (!uploadMid) {
              const sr = await fetch(`${API}/api/status`);
              const sd = await sr.json();
              uploadMid = sd.meeting?.id;
              if (uploadMid) S.mid = uploadMid; // update for future use
            }
            if (!uploadMid) { showModal(`<div class="modal-confirm-title">No active meeting</div><div class="modal-confirm-message">Start a meeting before uploading slides.</div><div class="modal-confirm-actions"><button class="modal-btn" data-modal-action="close">OK</button></div>`, 'confirm'); return; }
            _ensureSlideViewer();
            S.slideViewerEl.style.display = '';
            // Mount the slides panel into the layout NOW - presets that
            // include a slides slot (translator, triple) won't render
            // that slot until slide availability flips true, so the
            // user would otherwise see nothing during upload +
            // processing.
            try {
              window.dispatchEvent(new CustomEvent('popout-availability:change', {
                detail: { slides: true },
              }));
            } catch {}
            // Scope the progress lookup to the viewer element - `sv-progress`
            // lives inside S.slideViewerEl and is only reachable via
            // document.getElementById AFTER the layout renderer has
            // inserted the viewer into the DOM. Query by scope so we
            // can always update the progress text.
            const getProgressEl = () => S.slideViewerEl?.querySelector('#sv-progress') || progressEl;
            const prog0 = getProgressEl();
            if (prog0) prog0.textContent = 'Uploading...';
            const resp = await fetch(`${API}/api/meetings/${_enc(uploadMid)}/slides/upload`, { method: 'POST', body: formData });
            if (!resp.ok) {
              const err = await resp.json().catch(() => ({}));
              throw new Error(err.error || `Upload failed: ${resp.status}`);
            }
            const data = await resp.json();
            S.slideState.deckId = data.deck_id;
            S.slideState.meetingId = uploadMid;
            const prog1 = getProgressEl();
            if (prog1) prog1.textContent = 'Processing...';
            // If the user uploaded while in a slide-less preset
            // (Translate / Translate+terminal), promote them to
            // Presentation so the deck they just uploaded is actually
            // visible instead of silently landing off-screen.
            try {
              const P = window.PopoutLayoutPresets;
              const state = window._popoutLayoutState?.();
              const cur = state?.preset;
              if (P && cur && cur !== 'custom' && !P.hasSlides(cur)) {
                // Prefer the user's last slide-bearing choice (e.g.
                // `triple` if they've gravitated to that), falling back
                // to `translator` only when never set.
                const target = state?.lastSlidePreset || 'translator';
                await window._popoutApplyPreset?.(target);
              }
            } catch {}
            // Resolve the real total_slides + deck source/target by
            // polling /api/meetings/{mid}/slides (same logic used on
            // popout boot). The earlier fix called _showSlides(0, ...)
            // optimistically - but total=0 means the prev/next
            // bounds-check (`newIdx >= S.slideState.total`) refuses
            // every navigation until slide_deck_changed arrives. Route
            // through _restoreSlideState so we never land in state with
            // a mounted deck we can't navigate.
            try { _restoreSlideState(); } catch {}
          } catch (err) {
            showModal(`<div class="modal-confirm-title">Upload failed</div><div class="modal-confirm-message">${esc(err.message)}</div><div class="modal-confirm-actions"><button class="modal-btn" data-modal-action="close">OK</button></div>`, 'confirm');
            const progErr = S.slideViewerEl?.querySelector('#sv-progress') || progressEl;
            if (progErr) progErr.textContent = '';
          }
          slidesInput.value = '';
        });
      }

      // ── Slide state restore on popout (re)load ───────────────
      // Survive a server restart, page reload, or popout window reopen
      // by issuing ONE fetch on boot. If the meeting has a deck, mount
      // it immediately + restore the user's last-viewed slide index
      // from localStorage. If the deck isn't loaded yet, the WS
      // `slide_deck_changed` event handler (further down in the WS
      // message switch) picks up the deck arrival and runs the same
      // restore path - no polling loop needed.
      const _LAST_SLIDE_KEY = slideIdxForDeck;
      let _slideRestoreDone = false;
      async function _restoreSlideState() {
        if (_slideRestoreDone) return;
        const checkMid = S.mid;
        if (!checkMid) return;
        try {
          const r = await fetch(`${API}/api/meetings/${_enc(checkMid)}/slides`);
          if (!r.ok) return;
          const meta = await r.json();
          if (!meta || !meta.deck_id || !meta.total_slides) return;
          // If the deck has changed since the user's last visit,
          // toss the stale localStorage entry so we don't jump
          // them to a slide index from a different deck.
          let restored = 0;
          try {
            const v = localStorage.getItem(_LAST_SLIDE_KEY(meta.deck_id));
            if (v != null) restored = Math.max(0, Math.min(meta.total_slides - 1, parseInt(v, 10) || 0));
          } catch {}
          const idx = (meta.current_slide_index && meta.current_slide_index > 0)
            ? meta.current_slide_index
            : restored;
          _showSlides(meta.total_slides, meta.deck_id, {
            startIndex: idx,
            sourceLang: (meta.source_lang || '').toLowerCase() || null,
            targetLang: (meta.target_lang || '').toLowerCase() || null,
          });
          _slideRestoreDone = true;
          // On cold reopen the slide image often loads from the
          // browser cache before the layout renderer has computed
          // pane widths - `_autoSizeSlidePane` then reads
          // ``clientWidth: 0`` and bails. Re-fire after the next
          // animation frame AND again after a layout-settle delay
          // so the pane reaches its optimal height once the
          // layout has finished mounting. Both calls are idempotent.
          requestAnimationFrame(() => {
            if (typeof _autoSizeSlidePane === 'function') _autoSizeSlidePane();
          });
          setTimeout(() => {
            if (typeof _autoSizeSlidePane === 'function') _autoSizeSlidePane();
          }, 250);
        } catch {}
      }
      _restoreSlideState();

  // Publish the cross-boundary callables the runtime invokes:
  // * ensureSlideViewer - slides-panel registry `ensure()` root
  // * autoSizeSlidePane - preset-switch + popout-layout:resize sizing
  // * handleSlideWsEvent - slide_* WS dispatch
  // (`_showSlides` / `_restoreSlideState` are only called internally
  // from within this module, so they're intentionally not exposed.)
  S.ensureSlideViewer = _ensureSlideViewer;
  S.autoSizeSlidePane = _autoSizeSlidePane;
  S.handleSlideWsEvent = _handleSlideWsEvent;
}
