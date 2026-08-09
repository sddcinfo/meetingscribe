// Meeting Scribe - Pop-out window SPA.
//
// The pop-out (`?popout=view`) is the customer-facing surface: a clean
// translate/slides/terminal layout opened in its own browser window
// (often projected to a TV, floated in PiP, or mirrored to the HDMI
// kiosk). It runs in the SAME admin SPA bundle as the operator view
// but takes a completely different code path - different header
// chrome, its own WebSocket lifecycle (`/api/ws/view` with auto-
// reconnect + reset-state-on-meeting-rollover), its own slide
// viewer with pane-by-language alignment, its own keyboard nav, its
// own layout-preset picker (translate / translator / triple / etc.).
//
// The admin SPA boot orchestrator stamps `popout-view` + `view-only`
// onto `<body>` before any DOM measurements run so the CSS cascade is
// right at first paint. `features/popout-spa.bootstrap.js` then gates
// on `?popout=` and calls `bootPopoutSpa()` exactly once.
//
// Dependency surface (all via clean named imports):
// state.js - `state`, `store` singletons
// lib/escape.js - `esc` (HTML-escape helper used in innerHTML strings)
// lib/meeting-url.js- `_enc` (encodeURIComponent shorthand)
// lib/time-format.js- `formatTime` (transcript clock formatter)
// lib/lang-helpers.js- `getLangA` / `getLangB` / `isMonolingual`
// compact-grid.js - `CompactGridRenderer` (transcript surface)
// column-headers.js - `updateColumnHeaders` (called via _updateColumnHeaders wrapper)
// speaker-registry.js- `_speakerRegistry`, `refreshTranscriptSpeakerLabels`, `renameSpeaker`
// live-session.js - `ingestFromLiveWs` (SegmentStore.ingest + test hook)
// bg-finalize-toast.js- `_renderBackgroundFinalizeToast`
// modal-system.js - `showModal` (inline `data-modal-action="close"` resolves via window.*)
//
// Window globals consumed: `PopoutLayoutPresets`, `PopoutLayoutStorage`,
// `PopoutLayoutRender`, `PopoutPanelRegistry`, `TerminalPanel` (lazy-loaded),
// plus the test hooks (`__test_msg_log`, `__test_unhandled_count`,
// `__test_unhandled_types`) the cross-window-sync browser test depends on.

import { CompactGridRenderer } from "./compact-grid.js";
import { formatTime } from "../lib/time-format.js";
import { KEYS } from "../lib/storage-keys.js";
import { setLangDisplay } from "../lib/lang-display.js";
// The async runtime body (WS lifecycle, slide viewer, layout wiring,
// terminal panel, PiP) lives in the sibling runtime module so this
// file stays under the per-file line budget. `runPopoutSpa` is the
// former `(async () => { … })();` IIFE body, now an async function
// invoked WITHOUT await (same fire-and-forget semantics).
import { runPopoutSpa } from "./popout-spa-runtime.js";

export function bootPopoutSpa() {
  document.getElementById('meeting-mode').style.display = '';

  const popHeader = document.createElement('div');
  popHeader.className = 'popout-header';
  popHeader.innerHTML = `
    <div class="popout-header-left">
      <div class="popout-dot"></div>
      <span class="popout-title">Meeting Scribe</span>
      <span class="popout-lang" id="popout-lang-label"></span>
    </div>
    <div class="popout-header-right">
      <div class="popout-lang-toggle" role="tablist" aria-label="Language display">
        <button class="popout-btn popout-lang-btn" id="popout-lang-both" data-mode="both" title="Show both languages">Both</button>
        <button class="popout-btn popout-lang-btn" id="popout-lang-a" data-mode="a" title="Show language A only"></button>
        <button class="popout-btn popout-lang-btn" id="popout-lang-b" data-mode="b" title="Show language B only"></button>
      </div>
      <button class="popout-btn" id="popout-direction" title="Toggle scroll direction">↑ Newest first</button>
      <!-- Options are rebuilt by _alignSlideLanguageToMeeting() from the
           actual meeting language_pair so any pair the user picks shows
           up here (not just the original ja/en/zh/ko hardcoded set). -->
      <select class="popout-slides-lang" id="popout-slides-lang" title="Slide language pair (Auto = follow speech direction)">
        <option value="auto">Auto</option>
      </select>
      <label class="popout-btn" id="popout-slides-btn" title="Upload PPTX slides for translation">
        Slides <input type="file" accept=".pptx,.potx,.pptm,.ppsx,.ppsm" id="popout-slides-input" style="display:none">
      </label>
      <button class="popout-btn popout-text-size" id="popout-text-smaller" title="Decrease text size">A-</button>
      <button class="popout-btn popout-text-size" id="popout-text-larger" title="Increase text size">A+</button>
      <select class="popout-layout-picker" id="popout-layout-picker" title="Layout (Ctrl+Shift+L cycles)">
        <option value="translate">Translate</option>
        <option value="translator">Presentation</option>
        <option value="triple">Triple stack</option>
        <option value="terminal">Translate + terminal</option>
      </select>
      <button class="popout-btn" id="popout-qr-btn" title="Show WiFi QR code">QR</button>
      <div class="popout-qr" id="popout-qr" style="display:none"></div>
    </div>
  `;
  document.body.insertBefore(popHeader, document.querySelector('main'));

  window._gridRenderer = new CompactGridRenderer(document.getElementById("transcript-grid"), null, formatTime);

  // Direction toggle - persisted
  const savedDir = localStorage.getItem(KEYS.popout.direction) || 'newest';
  const dirBtn = document.getElementById('popout-direction');
  if (savedDir === 'oldest') {
    dirBtn.textContent = '↓ Oldest first';
    setTimeout(() => {
      if (window._gridRenderer && window._gridRenderer._newestFirst) {
        window._gridRenderer.toggleDirection();
      }
    }, 100);
  }
  dirBtn.addEventListener('click', () => {
    const newestFirst = window._gridRenderer.toggleDirection();
    dirBtn.textContent = newestFirst ? '↑ Newest first' : '↓ Oldest first';
    localStorage.setItem(KEYS.popout.direction, newestFirst ? 'newest' : 'oldest');
  });

  // Text size controls - A+/A- with localStorage persistence
  let _textScale = parseFloat(localStorage.getItem(KEYS.scribe.textScale) || '1');
  function _applyTextScale() {
    document.documentElement.style.setProperty('--text-scale', _textScale.toFixed(2));
    localStorage.setItem(KEYS.scribe.textScale, _textScale.toFixed(2));
  }
  _applyTextScale();
  document.getElementById('popout-text-larger')?.addEventListener('click', () => {
    _textScale = Math.min(2.5, _textScale + 0.15);
    _applyTextScale();
  });
  document.getElementById('popout-text-smaller')?.addEventListener('click', () => {
    _textScale = Math.max(0.5, _textScale - 0.15);
    _applyTextScale();
  });

  // Language mode toggle - both | a | b. Popout default is "both"
  // (the customer-facing surface shows the speaker's source AND the
  // translation side-by-side). The single-column English default
  // applies only to the admin transcript (see
  // recording-lifecycle.js startRecording).
  //
  // Body-attribute + button updates flow through the shared
  // lang-display helper so admin and popout share one source of
  // truth - BUT we pass `persist: false` so the popout writes its
  // choice to its OWN `popout_lang_mode` storage key, not the
  // admin-scoped `scribe.admin.lang_display`. Otherwise every
  // popout open would clobber the admin's persisted choice (cross-
  // pollution caught 2026-05-27).
  const setLangMode = (mode) => {
    setLangDisplay(mode, { persist: false });
    try { localStorage.setItem(KEYS.popout.langMode, mode); } catch {}
  };

  document.querySelectorAll('.popout-lang-btn').forEach(btn => {
    btn.addEventListener('click', () => setLangMode(btn.dataset.mode));
  });

  // Restore saved mode; cold-open default is "both".
  setLangMode(localStorage.getItem(KEYS.popout.langMode) || 'both');

  // Load meeting data + connect WS
  // Hand off to the async runtime. Called WITHOUT await - identical
  // fire-and-forget semantics to the former self-invoking IIFE. The
  // moved body has no free variables from this setup block (verified
  // at extraction), so `ctx` is empty; it remains the explicit
  // closure-dependency channel if a local ever needs threading.
  runPopoutSpa({});
}
