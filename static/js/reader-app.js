const API = location.origin;
const _wsO = window.__SCRIBE_WS_OVERRIDE || null;
const WSP = _wsO ? 'wss:' : (location.protocol === 'https:' ? 'wss:' : 'ws:');
const WSH = _wsO ? _wsO.replace(/^wss?:\/\//, '') : location.host;
// Dynamic cap: fill available pane height. Recalculated on first render.
let MAX_VISIBLE = 20;

let languages = {};
let langA = null;
let langB = null;
// Monolingual meeting (single language_pair entry). Tracked as module state,
// NOT read back off `document.body.classList`, because Document PiP moves the
// transcript into its own document whose body never carries the `monolingual`
// class. The vertical-layout decision keys off this flag + `langA`.
let _monolingual = false;
const segments = new Map();
const pending = new Map();

const scrollA = document.getElementById('scroll-a');
const scrollB = document.getElementById('scroll-b');
const liveA = document.getElementById('live-a');
const liveB = document.getElementById('live-b');
const labelA = document.getElementById('label-a');
const labelB = document.getElementById('label-b');
const waitEl = document.getElementById('r-waiting');
const splitEl = document.getElementById('r-split');
const dotEl = document.getElementById('r-dot');
const langLabel = document.getElementById('r-lang-label');
const dirBtn = document.getElementById('r-dir-btn');

// Direction: newest-first matches the guest view default. Persisted so
// the toggle survives reloads on the same kiosk/iPad.
let newestFirst = (localStorage.getItem('reader_newestFirst') ?? 'true') !== 'false';

function _syncDirBtn() {
  dirBtn.textContent = newestFirst ? '↑ Newest' : '↓ Oldest';
}

// Pin the scroll to the newest segment. Horizontal mode scrolls the block
// (vertical) axis; vertical (tategaki) mode scrolls the inline (horizontal)
// axis instead, where Chrome's vertical-rl runs scrollLeft 0 -> negative as
// columns advance leftward, so the block-end (newest) edge is the most
// negative scrollLeft.
function _scrollToNewest(scroll) {
  const vertical = scroll.ownerDocument.body.classList.contains('float-vertical');
  if (vertical) {
    scroll.scrollLeft = newestFirst ? 0 : -(scroll.scrollWidth - scroll.clientWidth);
  } else {
    scroll.scrollTop = newestFirst ? 0 : scroll.scrollHeight;
  }
}

function _applyReaderDirection() {
  for (const scroll of [scrollA, scrollB]) {
    const live = scroll.querySelector('.live');
    const segs = [...scroll.querySelectorAll('.seg')];
    segs.forEach(s => s.remove());
    if (newestFirst) {
      scroll.prepend(live);
      // Oldest was first in DOM; reversing + inserting after .live one
      // by one lands the newest directly under .live.
      segs.reverse().forEach(s => live.after(s));
    } else {
      scroll.appendChild(live);
      segs.reverse().forEach(s => scroll.insertBefore(s, live));
    }
    requestAnimationFrame(() => {
      _scrollToNewest(scroll);
    });
  }
}

_syncDirBtn();
_applyReaderDirection();

dirBtn.addEventListener('click', () => {
  newestFirst = !newestFirst;
  localStorage.setItem('reader_newestFirst', String(newestFirst));
  _syncDirBtn();
  _applyReaderDirection();
});

// Text size controls (A+/A-)
let _rTextScale = parseFloat(localStorage.getItem('scribe_text_scale') || '1');
function _rApplyTextScale() {
  document.documentElement.style.setProperty('--text-scale', _rTextScale.toFixed(2));
  localStorage.setItem('scribe_text_scale', _rTextScale.toFixed(2));
}
_rApplyTextScale();
document.getElementById('r-text-larger').addEventListener('click', () => {
  _rTextScale = Math.min(2.5, _rTextScale + 0.15);
  _rApplyTextScale();
});
document.getElementById('r-text-smaller').addEventListener('click', () => {
  _rTextScale = Math.max(0.5, _rTextScale - 0.15);
  _rApplyTextScale();
});

// Cross-window text-scale sync. The parent popout's A+/A- buttons
// postMessage their current --text-scale value when this page is
// loaded inside a Document Picture-in-Picture iframe. Origin-checked
// - we only accept messages from the same origin that served this
// page. Idempotent: noop if the value matches what we already have.
window.addEventListener('message', (evt) => {
  if (evt.origin !== location.origin) return;
  const data = evt.data;
  if (!data || data.kind !== 'scribe-text-scale') return;
  // While floating, font size is owned by the float config (float_font_scale,
  // the settings-panel slider) via _applyFloatConfig. The popout's A+/A- push
  // their own --text-scale here; honoring it would clobber the config scale and
  // make the slider look "broken". Ignore it in float mode.
  if (_floatActive) return;
  const next = parseFloat(data.scale);
  if (!Number.isFinite(next) || next <= 0) return;
  const clamped = Math.max(0.5, Math.min(2.5, next));
  if (Math.abs(clamped - _rTextScale) < 0.001) return;
  _rTextScale = clamped;
  _rApplyTextScale();
});

function esc(s) { const d = document.createElement('div'); d.textContent = s; return d.innerHTML; }

function langName(code) {
  const l = languages[code];
  return l ? (l.native_name || l.name) : code?.toUpperCase() || '?';
}

// `html` is a pre-rendered HTML body (already esc()'d plain text OR
// `furigana_html` ruby markup from the server). The caller decides which.
function addSeg(scroll, id, html, langClass) {
  let el = scroll.querySelector(`[data-seg="${id}"]`);
  if (!el) {
    el = document.createElement('div');
    el.className = 'seg';
    el.dataset.seg = id;
    const live = scroll.querySelector('.live');
    if (newestFirst) {
      live.after(el);
    } else {
      scroll.insertBefore(el, live);
    }
    // Drop the oldest once we exceed the cap. Oldest lives at the far
    // end of the scroll from .live in both directions.
    const segs = scroll.querySelectorAll('.seg');
    if (segs.length > MAX_VISIBLE) {
      (newestFirst ? segs[segs.length - 1] : segs[0]).remove();
    }
    requestAnimationFrame(() => {
      _scrollToNewest(scroll);
    });
  }
  el.innerHTML = `<div class="seg-text ${langClass}">${html}</div>`;
}

function renderSeg(id) {
  const evt = segments.get(id);
  if (!evt?.text) return;

  // Monolingual meetings (detected from meeting metadata in _initViewer):
  // everything flows into pane A, pane B is hidden via CSS. No
  // translation-target inference below.
  if (document.body.classList.contains('monolingual')) {
    if (!langA && evt.language) {
      langA = evt.language;
      labelA.textContent = langName(langA);
      langLabel.textContent = langName(langA);
    }
    const body = evt.furigana_html || esc(evt.text);
    const cls = evt.language === 'ja' ? 'ja' : '';
    addSeg(scrollA, id, body, cls);
    return;
  }

  // Detect languages from first segment with translation (bilingual only).
  if (!langA && evt.language) {
    langA = evt.language;
    labelA.textContent = langName(langA);
  }
  if (!langB && evt.translation?.target_language) {
    langB = evt.translation.target_language;
    labelB.textContent = langName(langB);
    langLabel.textContent = `${langName(langA)} / ${langName(langB)}`;
  }

  // Route by language, not by original/translation. Each segment
  // contributes to both panes: the original text goes to the pane matching
  // its language, the translation to the other pane.
  //
  // For each pane, prefer the server-rendered ruby HTML (`furigana_html` /
  // `translation.furigana_html`) when present so kanji shows pronunciation.
  // Fall back to esc()'d plain text for non-JA languages or before the
  // furigana revision lands.
  const origLang = evt.language;
  const trLang = evt.translation?.target_language;

  // Pane A body: original if it matches langA, otherwise translation
  let bodyA = null, classA = '';
  if (origLang === langA) {
    bodyA = evt.furigana_html || esc(evt.text);
    classA = langA === 'ja' ? 'ja' : '';
  } else if (trLang === langA && evt.translation?.text) {
    bodyA = evt.translation.furigana_html || esc(evt.translation.text);
    classA = langA === 'ja' ? 'ja' : '';
  }

  // Pane B body: original if it matches langB, otherwise translation
  let bodyB = null, classB = '';
  if (origLang === langB) {
    bodyB = evt.furigana_html || esc(evt.text);
    classB = langB === 'ja' ? 'ja' : '';
  } else if (trLang === langB && evt.translation?.text) {
    bodyB = evt.translation.furigana_html || esc(evt.translation.text);
    classB = langB === 'ja' ? 'ja' : '';
  }

  if (bodyA) addSeg(scrollA, id, bodyA, classA);
  if (bodyB) {
    addSeg(scrollB, id, bodyB, classB);
    liveB.textContent = '';
  }
}

// Merge an incoming event onto an existing record, taking the union of
// additive dimensions (translation, furigana_html, speakers). The server
// broadcasts each dimension independently and the translation rebroadcast
// does NOT carry furigana, so naive overwrite drops it. Mirror of the
// admin SegmentStore merge, simplified for this view.
function _mergeReader(existing, incoming) {
  if (!existing) return { ...incoming };
  const merged = { ...existing, ...incoming };
  if (existing.text && (!incoming.text || incoming.text.length < existing.text.length)) {
    merged.text = existing.text;
  }
  merged.revision = Math.max(existing.revision || 0, incoming.revision || 0);
  if (!merged.furigana_html && existing.furigana_html) {
    merged.furigana_html = existing.furigana_html;
  }
  const exTr = existing.translation;
  const inTr = incoming.translation;
  if (exTr?.text && !inTr?.text) {
    merged.translation = exTr;
  } else if (inTr?.text) {
    merged.translation = { ...inTr };
  } else if (exTr || inTr) {
    merged.translation = inTr || exTr;
  }
  if (exTr?.furigana_html && !merged.translation?.furigana_html) {
    merged.translation = { ...(merged.translation || {}), furigana_html: exTr.furigana_html };
  }
  return merged;
}

function ingest(evt) {
  const id = evt.segment_id;
  if (!id || !evt.text) return;

  if (!evt.is_final) {
    liveA.textContent = evt.text;
    return;
  }

  // Locate any prior copy (displayed OR pending) and merge into it. This
  // is what makes furigana survive: a furigana revision arriving while
  // the segment is still in `pending` (waiting for translation) gets
  // folded into the pending record, and the eventual promotion carries
  // the furigana along instead of overwriting it with the translation
  // event (which doesn't carry furigana_html).
  const wasInSegments = segments.has(id);
  const wasInPending = pending.has(id);
  const prior = wasInSegments ? segments.get(id) : (wasInPending ? pending.get(id) : null);
  const merged = _mergeReader(prior, evt);

  const hasTr = !!(merged.translation?.text && merged.translation.status === 'done');

  // Already displayed → update in place.
  if (wasInSegments) {
    segments.set(id, merged);
    renderSeg(id);
    return;
  }

  // Ready to display.
  if (hasTr) {
    if (wasInPending) pending.delete(id);
    segments.set(id, merged);
    liveA.textContent = '';
    liveB.textContent = '';
    renderSeg(id);
    return;
  }

  // Hold pending until translation arrives. 4 s safety net so a segment
  // that never gets a translation still surfaces eventually.
  pending.set(id, merged);
  liveA.textContent = merged.text;
  if (!wasInPending) {
    setTimeout(() => {
      if (pending.has(id) && !segments.has(id)) {
        segments.set(id, pending.get(id));
        pending.delete(id);
        liveA.textContent = '';
        liveB.textContent = '';
        renderSeg(id);
      }
    }, 4000);
  }
}

async function loadLangs() {
  try {
    const r = await fetch(`${API}/api/languages`);
    const d = await r.json();
    if (d.languages) {
      for (const l of d.languages) languages[l.code] = l;
    }
  } catch {}
}

let _wsc = false;
let _kaInterval = null;
function connectWs() {
  if (_wsc) return;
  _wsc = true;
  const ws = new WebSocket(`${WSP}//${WSH}/api/ws/view`);
  ws.onmessage = (e) => { try { ingest(JSON.parse(e.data)); } catch {} };
  ws.onclose = () => {
    _wsc = false;
    if (_kaInterval) { clearInterval(_kaInterval); _kaInterval = null; }
    dotEl.classList.add('idle');
    setTimeout(poll, 3000);
  };
  ws.onopen = () => { dotEl.classList.remove('idle'); };
  _kaInterval = setInterval(() => {
    if (ws.readyState === WebSocket.OPEN) ws.send('ping');
  }, 30000);
}

async function poll() {
  try {
    const r = await fetch(`${API}/api/status`);
    if (!r.ok) throw 0;
    const d = await r.json();
    if (d.meeting?.state === 'recording') {
      if (!Object.keys(languages).length) await loadLangs();
      waitEl.style.display = 'none';
      splitEl.style.display = '';
      dotEl.classList.remove('idle');
      if (!_wsc) connectWs();
      return;
    }
  } catch {}
  waitEl.style.display = '';
  splitEl.style.display = 'none';
  dotEl.classList.add('idle');
  setTimeout(poll, 3000);
}

// A backgrounded tab throttles both the keepalive ping and the reconnect
// timer, so a backgrounded popout/float silently loses its /api/ws/view
// socket (the server closes on its 45s ping-timeout) and freezes on the last
// frame while the throttled timers sleep. On refocus, reconnect + resync
// immediately instead of waiting for the next (throttled) poll tick. This is
// why the main/active tab and the in-page float kept updating but a popped-out
// window did not.
function _reconnectOnFocus() {
  if (document.visibilityState === 'visible' && !_wsc) poll();
}
document.addEventListener('visibilitychange', _reconnectOnFocus);
window.addEventListener('focus', _reconnectOnFocus);

// ── Slide viewer ────────────────────────────────────────────
// Dynamically load slide-viewer.js and initialize
(function() {
  const script = document.createElement('script');
  script.src = '/static/js/slide-viewer.js';
  script.onload = function() {
    const container = document.getElementById('slide-viewer-container');
    let slideViewer = null;

    // Patch the WS message handler to forward slide events
    const origOnMessage = null;
    const _origIngest = window.ingest || function(){};

    // Override connectWs to intercept slide events
    const _origConnectWs = connectWs;
    connectWs = function() {
      if (_wsc) return;
      _wsc = true;
      const ws = new WebSocket(WSP + '//' + WSH + '/api/ws/view');
      ws.onmessage = function(e) {
        try {
          const data = JSON.parse(e.data);
          // Forward slide events to viewer
          if (slideViewer && (
            data.type === 'slide_deck_changed' ||
            data.type === 'slide_change' ||
            data.type === 'slide_job_progress'
          )) {
            slideViewer.handleWsEvent(data);
          }
          // Regular transcript events
          if (data.segment_id) {
            ingest(data);
          }
        } catch {}
      };
      ws.onclose = function() {
        _wsc = false;
        if (_kaInterval) { clearInterval(_kaInterval); _kaInterval = null; }
        dotEl.classList.add('idle');
        setTimeout(poll, 3000);
      };
      ws.onopen = function() { dotEl.classList.remove('idle'); };
      _kaInterval = setInterval(function() {
        if (ws.readyState === WebSocket.OPEN) ws.send('ping');
      }, 30000);
    };

    const _origPoll = poll;
    const _initViewer = async function(meetingId) {
      // Drive monolingual layout from meeting metadata, not from segment
      // content. A bilingual meeting can legitimately have early
      // untranslated segments while translation catches up - inferring
      // the layout from segment sparsity would misclassify it. If the
      // metadata fetch fails (offline / stale) we leave the default
      // two-pane layout intact.
      try {
        const mr = await fetch(API + '/api/meetings/' + encodeURIComponent(meetingId));
        if (mr.ok) {
          const md = await mr.json();
          const lp = md?.meta?.language_pair;
          if (Array.isArray(lp) && lp.length === 1) {
            document.body.classList.add('monolingual');
            _monolingual = true;
            langA = lp[0];
            langB = null;
            labelA.textContent = langName(langA);
            langLabel.textContent = langName(langA);
          } else if (Array.isArray(lp) && lp.length === 2) {
            document.body.classList.remove('monolingual');
            _monolingual = false;
          }
          // Meeting language now known: (re)resolve vertical layout on the
          // document that paints the transcript (main page or the PiP window).
          _applyVerticalMode(scrollA.ownerDocument);
        }
      } catch { /* best-effort; keep default two-pane layout */ }

      if (!slideViewer) {
        slideViewer = new SlideViewer(container, meetingId, {
          isAdmin: location.protocol === 'https:',
        });
        await slideViewer.checkExisting();
      }
    };

    // Patch poll to capture meeting ID
    const __origPoll = poll;
    poll = async function() {
      try {
        const r = await fetch(API + '/api/status');
        if (!r.ok) throw 0;
        const d = await r.json();
        if (d.meeting && d.meeting.state === 'recording') {
          if (!Object.keys(languages).length) await loadLangs();
          waitEl.style.display = 'none';
          splitEl.style.display = '';
          dotEl.classList.remove('idle');
          await _initViewer(d.meeting.meeting_id);
          if (!_wsc) connectWs();
          return;
        }
      } catch {}
      waitEl.style.display = '';
      splitEl.style.display = 'none';
      dotEl.classList.add('idle');
      if (slideViewer) { slideViewer.hide(); slideViewer = null; }
      setTimeout(poll, 3000);
    };
  };
  document.head.appendChild(script);
})();

// ── Float (text-only overlay) styling ───────────────────────
// The reader doubles as the "float": a chrome-free strip showing only
// the transcript text, floated above other apps in a Chrome Document
// Picture-in-Picture window.
//
// We apply float styling when EITHER the page was opened with
// `?float=1` (the popout's PiP iframe does this) OR the reader's own
// Float button opened a PiP window. The normal iPad/TV reader (no
// `?float=1`, no PiP) is left untouched.
//
// Config comes from the server (`/api/float/config`) so the operator
// can tune opacity, panes, font size, and chrome from the pop-out's
// Float settings panel on a different machine - localStorage cannot
// bridge that gap. The fetch is best-effort; on failure we fall back
// to sensible float defaults so the overlay still renders text.
const FLOAT_CTX = new URLSearchParams(location.search).get('float') === '1';
let _floatActive = FLOAT_CTX;
let _floatCfg = null;

// Apply (or clear) float styling on a target document. `doc` defaults
// to this page; the reader's own Float button passes the PiP window's
// document, since it MOVES the transcript DOM there - the float-mode
// class and the --float-opacity / --text-scale vars must live on the
// document that actually holds (and paints) the content.
function _applyFloatConfig(doc = document) {
  const body = doc.body;
  if (!body) return;
  body.classList.toggle('float-mode', _floatActive);
  if (!_floatActive || !_floatCfg) return;
  const c = _floatCfg;
  // Panes: both | original (pane A only) | translation (pane B only).
  body.dataset.floatPanes = c.float_panes || 'both';
  body.classList.toggle('float-no-chrome', !c.float_show_chrome);
  body.classList.toggle('float-scrim', c.float_text_scrim !== false);
  const op = typeof c.float_opacity === 'number' ? c.float_opacity : 0.92;
  // Server font scale wins over the locally-stored A+/A- value while
  // floating so the operator's panel choice is what shows.
  const fs = typeof c.float_font_scale === 'number' ? c.float_font_scale : 1;
  const root = doc.documentElement;
  root.style.setProperty('--float-opacity', op.toFixed(3));
  root.style.setProperty('--text-scale', Math.max(0.5, Math.min(2.5, fs)).toFixed(2));

  // Styling/readability knobs (each falls back to its historical default).
  const num = (v, d) => (typeof v === 'number' ? v : d);
  const sv = (k, v) => root.style.setProperty(k, v);
  sv('--float-text-color', c.float_text_color || '#ffffff');
  sv('--float-font-weight', String(num(c.float_font_weight, 600)));
  sv('--float-line-height', String(num(c.float_line_height, 1.3)));
  sv('--float-text-align', c.float_text_align || 'left');
  sv('--float-padding', num(c.float_padding, 16) + 'px');
  sv('--float-outline-color', c.float_outline_color || '#000000');
  sv('--float-outline-width', num(c.float_outline_width, 2) + 'px');
  sv('--float-backdrop-blur', num(c.float_backdrop_blur, 0) + 'px');
  sv('--float-shadow-strength', String(num(c.float_shadow_strength, 1)));
  sv('--float-bg', _hexToRgba(c.float_bg_color || '#000000', num(c.float_bg_opacity, 0.55)));
  // Font family: one curated class drives the real stack (defined in CSS).
  const fam = c.float_font_family || 'system';
  ['system', 'sans', 'serif', 'mono', 'rounded'].forEach(
    (k) => body.classList.toggle('float-font-' + k, k === fam),
  );
  // Japanese typeface: gothic (default) or mincho (serif). The class swaps
  // --font-ja in CSS, so .ja text picks up the chosen face.
  body.classList.toggle('float-ja-mincho', (c.float_ja_font || 'gothic') === 'mincho');
  body.classList.toggle('float-outline', !!c.float_outline);
  const bgMode = c.float_bg_mode || 'none';
  body.classList.toggle('float-bg-per-line', bgMode === 'per_line');
  body.classList.toggle('float-bg-panel', bgMode === 'panel');
  _applyVerticalMode(doc);
}

// Resolve the vertical (Japanese tategaki) layout and toggle `float-vertical`
// on the painting document's body. Vertical applies ONLY to a monolingual
// Japanese meeting (never a dual-language float). `auto` (the default) picks
// vertical for monolingual JA; `horizontal` forces it off; `vertical` is the
// explicit opt-in but still requires monolingual JA to have any effect.
function _applyVerticalMode(doc = document) {
  const body = doc && doc.body;
  if (!body) return;
  const mode = (_floatCfg && _floatCfg.float_writing_mode) || 'auto';
  // Explicit 'vertical' is honored as-is (the operator asked for tategaki).
  // 'horizontal' forces it off. 'auto' goes vertical only for a detected
  // monolingual Japanese meeting.
  let vertical;
  if (mode === 'vertical') vertical = true;
  else if (mode === 'horizontal') vertical = false;
  else vertical = _monolingual && langA === 'ja';
  body.classList.toggle('float-vertical', vertical);
}

// Parse a #rgb / #rrggbb / #rrggbbaa color into an rgba() string with the
// given alpha (the explicit bg_opacity wins over any alpha in the hex).
function _hexToRgba(hex, alpha) {
  let h = String(hex || '#000000').replace('#', '');
  if (h.length === 3) h = h.split('').map((ch) => ch + ch).join('');
  if (h.length === 8) h = h.slice(0, 6);
  const n = parseInt(h, 16) || 0;
  const a = Math.max(0, Math.min(1, typeof alpha === 'number' ? alpha : 1));
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${a})`;
}

async function _loadFloatConfig() {
  try {
    const r = await fetch(`${API}/api/float/config`);
    if (r.ok) _floatCfg = await r.json();
  } catch { /* keep float defaults */ }
  _applyFloatConfig();
}

if (FLOAT_CTX) _loadFloatConfig();

// Live-restyle: the pop-out's Float settings panel broadcasts config here on
// every control change (and on save), so the float updates in real time as the
// operator drags a slider - no reload, so transcript history is preserved.
let _lastLiveCfgAt = 0;
try {
  const _floatChan = new BroadcastChannel('scribe-float-config');
  _floatChan.onmessage = (e) => {
    if (_floatActive && e.data && typeof e.data === 'object') {
      _floatCfg = e.data;
      _lastLiveCfgAt = Date.now();
      // Re-style the document that actually paints the float. When floating in
      // a Document PiP window the transcript root lives there, NOT in this main
      // page, so a bare _applyFloatConfig() (default `document`) would restyle
      // the hidden main page and the float would never update.
      _applyFloatConfig(scrollA.ownerDocument);
    }
  };
} catch { /* BroadcastChannel unsupported: float picks up config on next open */ }

// Poll the public config endpoint while floating as a backstop to the
// BroadcastChannel live-restyle (e.g. if the settings panel and the float live
// in contexts the channel didn't bridge). Cheap (a few hundred bytes) and only
// while float mode is active. CSS is re-applied in place, no reload, so the
// transcript history is preserved.
let _floatCfgRaw = '';
async function _pollFloatConfig() {
  if (!_floatActive) return;
  // Don't fight live tuning: while the operator is dragging sliders the panel
  // broadcasts unsaved config here; re-applying the (older) persisted server
  // config every 3 s would yank the float back and forth. Skip the poll for a
  // few seconds after the last live broadcast.
  if (Date.now() - _lastLiveCfgAt < 6000) return;
  try {
    const r = await fetch(`${API}/api/float/config`);
    if (!r.ok) return;
    const txt = await r.text();
    if (txt === _floatCfgRaw) return;
    _floatCfgRaw = txt;
    _floatCfg = JSON.parse(txt);
    // Same as the BroadcastChannel path: target the painting document (the PiP
    // window when floating) so live config changes reach the float.
    _applyFloatConfig(scrollA.ownerDocument);
  } catch { /* keep current styling */ }
}
if (FLOAT_CTX) setInterval(_pollFloatConfig, 3000);

// ── Document Picture-in-Picture overlay ─────────────────────
// Chrome 116+: float the transcript above fullscreen apps.
const pipBtn = document.getElementById('pip-btn');
if ('documentPictureInPicture' in window) {
  pipBtn.style.display = '';
  let pipWin = null;

  pipBtn.addEventListener('click', async () => {
    if (pipWin) {
      pipWin.close();
      pipWin = null;
      return;
    }
    try {
      const _w = _floatCfg?.float_width;
      const _h = _floatCfg?.float_height;
      pipWin = await documentPictureInPicture.requestWindow({
        width: (typeof _w === 'number' ? _w : Math.min(800, Math.round(screen.width * 0.6))),
        height: (typeof _h === 'number' ? _h : Math.min(400, Math.round(screen.height * 0.35))),
      });
      // Entering PiP via the reader's own button is a float context.
      // Load config (best-effort) so the strip below is configured.
      _floatActive = true;
      if (!_floatCfg) {
        try {
          const r = await fetch(`${API}/api/float/config`);
          if (r.ok) _floatCfg = await r.json();
        } catch { /* keep defaults */ }
      }
      for (const sheet of document.styleSheets) {
        try {
          const style = pipWin.document.createElement('style');
          for (const rule of sheet.cssRules) style.textContent += rule.cssText + '\n';
          pipWin.document.head.appendChild(style);
        } catch { /* cross-origin sheet, skip */ }
      }
      // Move the root element into the PiP window; the styling must target THAT doc.
      const root = document.querySelector('.root');
      pipWin.document.body.appendChild(root);
      _applyFloatConfig(pipWin.document);
      pipBtn.textContent = 'Unfloat';

      // When PiP window closes, move content back
      pipWin.addEventListener('pagehide', () => {
        document.body.appendChild(pipWin.document.querySelector('.root') || root);
        pipBtn.textContent = 'Float';
        pipWin = null;
        // Leaving PiP: drop float styling unless the page itself was
        // opened as a dedicated float (`?float=1`).
        _floatActive = FLOAT_CTX;
        _applyFloatConfig();
      });
    } catch (err) {
      console.warn('Document PiP failed:', err);
    }
  });
}

poll();
