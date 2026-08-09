// Meeting Scribe - Pop-out SPA language / meeting-meta helpers.
//
// The "the meeting's language pair just changed, refresh everything that
// depends on it" helpers, split out of `popout-spa-runtime.js` to keep that
// module under the 1000-line ceiling. Every free variable is module-scope
// (the imports below + the shared `state` singleton) or a DOM global, so
// these move cleanly; `runPopoutSpa` imports and calls them.

import { state } from "../state.js";
import {
  getLangA as _getLangA,
  getLangB as _getLangB,
  isMonolingual as _isMonolingual,
} from "../lib/lang-helpers.js";
import { KEYS } from "../lib/storage-keys.js";
import { updateColumnHeaders as _updateColumnHeadersRaw } from "./column-headers.js";

// Thin wrapper so callers can `_updateColumnHeaders()` without threading
// `state` through every call site.
function _updateColumnHeaders() {
  return _updateColumnHeadersRaw(state);
}

// Reflect monolingual mode on <body> so CSS hides the A/Both/B toggle, the
// slide-language dropdown, and the translated-slides sub-pane - freeing up
// real estate for the original deck.
export function _applyMonolingualBody() {
  document.body.classList.toggle('monolingual', _isMonolingual());
}

// Single entry point for "the meeting's language pair just changed - refresh
// every part of the popout that depends on it". Used by the init fetch, the
// meeting_started WS handler, the meeting_meta_changed WS handler (live admin
// edits), and the WS reconnect path.
//
// Accepts the same shape both `meta` (from GET /api/meetings/{id}) and the WS
// event ({language_pair: [...], ...}) carry - read the `language_pair` field,
// ignore everything else.
export function _applyMeetingMeta(meta) {
  if (!meta) return;
  const lp = meta.language_pair;
  if (!Array.isArray(lp) || lp.length < 1 || lp.length > 2) return;
  const next = lp.join(',');
  // Avoid the cascade of secondary refreshes when nothing actually
  // changed (admin clicked Save without editing the pair).
  if (next === state.currentLanguagePair) return;
  state.currentLanguagePair = next;
  _updateColumnHeaders();
  _updatePopoutLangDisplay();
  _applyMonolingualBody();
  _alignSlideLanguageToMeeting();
}

export function _updatePopoutLangDisplay() {
  const langLabel = document.getElementById('popout-lang-label');
  const a = _getLangA();
  const b = _getLangB();
  const nameA = state.languageNames[a]?.name || a.toUpperCase();
  if (_isMonolingual()) {
    // Single language - no arrow, no B button label.
    if (langLabel) langLabel.textContent = nameA;
    return;
  }
  const nameB = state.languageNames[b]?.name || b.toUpperCase();
  if (langLabel) langLabel.textContent = `${nameA} ↔ ${nameB}`;
  const langBtnA = document.getElementById('popout-lang-a');
  const langBtnB = document.getElementById('popout-lang-b');
  if (langBtnA) langBtnA.textContent = nameA;
  if (langBtnB) langBtnB.textContent = nameB;
}

// Rebuild the slide-language dropdown to mirror the meeting's language_pair
// AND its direction (speech goes a→b, default slides go a→b too). Keeps the
// user's explicit pin if they set one in localStorage.
export function _alignSlideLanguageToMeeting() {
  const sel = document.getElementById('popout-slides-lang');
  if (!sel) return;
  const a = _getLangA();
  const b = _getLangB();
  if (!a || !b) return;

  const fwd = `${a}:${b}`;
  const rev = `${b}:${a}`;
  const nameA = (state.languageNames[a]?.name || a.toUpperCase());
  const nameB = (state.languageNames[b]?.name || b.toUpperCase());
  const desired = [
    { value: 'auto', label: `Auto (${nameA} → ${nameB})` },
    { value: fwd, label: `${nameA} → ${nameB}` },
    { value: rev, label: `${nameB} → ${nameA}` },
  ];
  // Only rebuild when the option set changes - avoids fighting the
  // user's open dropdown while they're choosing.
  const currentValues = Array.from(sel.options).map((o) => o.value);
  const desiredValues = desired.map((o) => o.value);
  if (
    currentValues.length !== desiredValues.length
    || currentValues.some((v, i) => v !== desiredValues[i])
  ) {
    sel.innerHTML = desired.map((o) =>
      `<option value="${o.value}">${o.label}</option>`
    ).join('');
  }

  // Restore the user's pin if it's still valid for this pair, else
  // fall back to "Auto" (which now means: use speech direction).
  const stored = (() => { try { return localStorage.getItem(KEYS.popout.slidesLang); } catch { return null; } })();
  if (stored && desiredValues.includes(stored)) {
    sel.value = stored;
  } else {
    sel.value = 'auto';
    // Drop a stale pin from a different language pair so it doesn't
    // resurrect itself if the user navigates back to that pair.
    if (stored && stored !== 'auto') {
      try { localStorage.removeItem(KEYS.popout.slidesLang); } catch {}
    }
  }
}
