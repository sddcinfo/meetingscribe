// Tests for the in-meeting glasses control strip's testable core
// (static/js/scribe/lib/glasses-strip.js) plus the wiring that makes it
// actually run (features/control-bar-glasses.bootstrap.js imported from
// scribe/index.js, stable ids in the control-bar markup, the
// body.recording visibility cascade in css/src/components/_state.css).
//
// Run: node --test tests/js/
//
// createGlassesStrip(els, deps) is dependency-injected (mirrors
// static/js/meeting-reconcile.js's createReconciler) specifically so this
// file can drive the real display-mode / TTS-pause / poll-gating logic
// without a browser DOM. The bootstrap itself only wires real globals in
// and is not re-executed here - same split the repo already uses (no
// *.bootstrap.js file is directly imported by any existing test; the
// logic they wire lives in a plain module that IS tested).

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { createGlassesStrip } from '../../static/js/scribe/lib/glasses-strip.js';

const here = dirname(fileURLToPath(import.meta.url));

// ── Fakes ──────────────────────────────────────────────────────────

function makeButton(id) {
  const classes = new Set();
  const attrs = {};
  const handlers = {};
  return {
    id,
    textContent: '',
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      toggle(c, force) {
        const on = force === undefined ? !classes.has(c) : !!force;
        if (on) classes.add(c); else classes.delete(c);
        return on;
      },
      contains: (c) => classes.has(c),
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    addEventListener(type, fn) { (handlers[type] = handlers[type] || []).push(fn); },
    click() { (handlers.click || []).forEach((fn) => fn({ currentTarget: this })); },
    _classes: classes,
  };
}

// Fake for a <input type="range"> slider: only needs `.value` plus a way to
// simulate the "change" event (fires on drag-release / arrow-key commit),
// distinct from a continuous "input" event the module deliberately does not
// listen to (one POST per release, not per drag tick).
function makeSlider(id, initial = '50') {
  const handlers = {};
  return {
    id,
    value: initial,
    addEventListener(type, fn) { (handlers[type] = handlers[type] || []).push(fn); },
    _change(value) {
      if (value !== undefined) this.value = String(value);
      (handlers.change || []).forEach((fn) => fn({ currentTarget: this }));
    },
  };
}

function makeImg() {
  const attrs = {};
  return {
    src: '',
    setAttribute(k, v) { attrs[k] = String(v); if (k === 'src') this.src = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; if (k === 'src') this.src = ''; },
  };
}

function makeBadge() {
  const classes = new Set();
  return {
    textContent: '',
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
    },
    _classes: classes,
  };
}

// Fake for the lightbox's fixed-viewport overlay: only needs the bit of
// `style` the module actually touches (display) plus a click listener
// that can distinguish a backdrop click (target is the overlay itself)
// from a click that bubbled up from a child (the card).
function makeOverlay() {
  const handlers = {};
  return {
    style: { display: '' },
    addEventListener(type, fn) { (handlers[type] = handlers[type] || []).push(fn); },
    _fireClick(target) { (handlers.click || []).forEach((fn) => fn({ target })); },
  };
}

function makeEls() {
  return {
    segBoth: makeButton('glasses-strip-seg-both'),
    segEn: makeButton('glasses-strip-seg-en'),
    segJa: makeButton('glasses-strip-seg-ja'),
    ttsBtn: makeButton('glasses-strip-tts-btn'),
    brightnessSlider: makeSlider('glasses-strip-brightness'),
    volumeSlider: makeSlider('glasses-strip-volume'),
    lensImg: makeImg(),
    lensBadge: makeBadge(),
    lensThumb: makeButton('glasses-strip-lens-thumb'),
    lightboxOverlay: makeOverlay(),
    lightboxImg: makeImg(),
    lightboxBadge: makeBadge(),
    lightboxClose: makeButton('glasses-lens-lightbox-close'),
  };
}

function makeBody(initialClasses = []) {
  const classes = new Set(initialClasses);
  const attrs = {};
  return {
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
    },
    hasAttribute: (k) => Object.prototype.hasOwnProperty.call(attrs, k),
    setAttribute: (k, v) => { attrs[k] = v; },
    removeAttribute: (k) => { delete attrs[k]; },
    _classes: classes,
  };
}

function makeDoc({ visibilityState = 'visible', recording = false } = {}) {
  const listeners = {};
  return {
    body: makeBody(recording ? ['recording'] : []),
    visibilityState,
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    _fire(type, evt) { (listeners[type] || []).forEach((fn) => fn(evt)); },
  };
}

function makeWin() {
  const listeners = {};
  return {
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    _dispatch(type, detail) { (listeners[type] || []).forEach((fn) => fn({ type, detail })); },
  };
}

function jsonResponse(body, { ok = true, status = 200 } = {}) {
  return { ok, status, json: async () => body };
}

/** Router-style fetch mock: routes[url] = (opts) => response (sync or async). */
function makeFetch(routes) {
  const calls = [];
  const fn = async (url, opts) => {
    calls.push({ url, opts });
    const handler = routes[url];
    if (!handler) throw new Error('unmocked url: ' + url);
    return handler(opts);
  };
  fn.calls = calls;
  return fn;
}

function makeTimers() {
  let seq = 0;
  const intervals = [];
  const cleared = [];
  return {
    setIntervalFn: (fn, ms) => {
      const handle = ++seq;
      intervals.push({ handle, fn, ms });
      return handle;
    },
    clearIntervalFn: (handle) => { cleared.push(handle); },
    intervals,
    cleared,
  };
}

function defaultRoutes(overrides = {}) {
  return {
    '/api/admin/audio/glasses': () => jsonResponse({ enabled: true }),
    '/api/admin/audio/glasses/status': () =>
      jsonResponse({ lens_display_mode: 'both', lens_brightness: 50, lens_volume: 50 }),
    '/api/admin/lens/current': () => jsonResponse({ active: true, frame_id: 'f-1', health: { state: 'idle' } }),
    // Echo the applied value, same shape the real server responds with
    // (routes/admin_audio.py's display-mode endpoint,
    // routes/admin_audio_glasses_controls.py's brightness/volume endpoints,
    // and routes/admin_audio_tts.py's tts/track endpoint).
    '/api/admin/audio/glasses/display-mode': (opts) => jsonResponse({ mode: JSON.parse(opts.body).mode }),
    '/api/admin/audio/glasses/brightness': (opts) => jsonResponse({ brightness: JSON.parse(opts.body).level }),
    '/api/admin/audio/glasses/volume': (opts) => jsonResponse({ volume: JSON.parse(opts.body).level }),
    '/api/admin/audio/tts/track': (opts) => {
      const body = JSON.parse(opts.body);
      return jsonResponse({ applied: true, track: body.track, enabled: body.enabled });
    },
    ...overrides,
  };
}

function build({ routes, recording = false, visibilityState = 'visible', ...timerOverrides } = {}) {
  const els = makeEls();
  const doc = makeDoc({ visibilityState, recording });
  const win = makeWin();
  const fetchFn = makeFetch(routes || defaultRoutes());
  const timers = makeTimers();
  const strip = createGlassesStrip(els, {
    doc,
    win,
    fetchFn,
    setIntervalFn: timerOverrides.setIntervalFn || timers.setIntervalFn,
    clearIntervalFn: timerOverrides.clearIntervalFn || timers.clearIntervalFn,
  });
  return { strip, els, doc, win, fetchFn, timers };
}

// ── Initial-state seeding ────────────────────────────────────────

test('seedInitialState fetches both endpoints with credentials before any control acts', async () => {
  const { strip, fetchFn } = build();
  await strip.seedInitialState();
  const urls = fetchFn.calls.map((c) => c.url).sort();
  assert.deepEqual(urls, ['/api/admin/audio/glasses', '/api/admin/audio/glasses/status']);
  for (const c of fetchFn.calls) assert.equal(c.opts.credentials, 'include');
});

test('seeds the TTS button from the real enabled state, not a default', async () => {
  const { strip, els } = build({
    routes: defaultRoutes({ '/api/admin/audio/glasses': () => jsonResponse({ enabled: false }) }),
  });
  await strip.seedInitialState();
  assert.equal(els.ttsBtn.textContent, 'Resume glasses audio');
  assert.ok(els.ttsBtn._classes.has('active-toggle'));
});

test('seeds the active segment from the real lens_display_mode, not a default', async () => {
  const { strip, els } = build({
    routes: defaultRoutes({ '/api/admin/audio/glasses/status': () => jsonResponse({ lens_display_mode: 'ja' }) }),
  });
  await strip.seedInitialState();
  assert.ok(els.segJa._classes.has('active-toggle'));
  assert.ok(!els.segBoth._classes.has('active-toggle'));
  assert.ok(!els.segEn._classes.has('active-toggle'));
});

test('TTS button renders a neutral label (not a guessed paused/resumed state) before any state lands', () => {
  const { strip, els } = build();
  strip.applyTtsEnabled(null);
  assert.equal(els.ttsBtn.textContent, 'Glasses audio');
  assert.ok(!els.ttsBtn._classes.has('active-toggle'));
});

// ── Segmented display-mode control ───────────────────────────────

test('clicking EN posts the display-mode endpoint with mode=en', async () => {
  const { strip, els, fetchFn } = build();
  strip.init();
  await new Promise((r) => setImmediate(r));
  fetchFn.calls.length = 0;
  els.segEn.click();
  await new Promise((r) => setImmediate(r));
  const call = fetchFn.calls.find((c) => c.url === '/api/admin/audio/glasses/display-mode');
  assert.ok(call, 'display-mode endpoint was not called');
  assert.equal(call.opts.method, 'POST');
  assert.deepEqual(JSON.parse(call.opts.body), { mode: 'en' });
  assert.ok(els.segEn._classes.has('active-toggle'), 'EN should be the active segment after the applied response');
});

test('clicking Both and JA post their own mode value', async () => {
  const { strip, els, fetchFn } = build();
  strip.init();
  await new Promise((r) => setImmediate(r));

  fetchFn.calls.length = 0;
  els.segJa.click();
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(
    JSON.parse(fetchFn.calls.find((c) => c.url.endsWith('display-mode')).opts.body),
    { mode: 'ja' },
  );

  fetchFn.calls.length = 0;
  els.segBoth.click();
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(
    JSON.parse(fetchFn.calls.find((c) => c.url.endsWith('display-mode')).opts.body),
    { mode: 'both' },
  );
});

// ── Brightness/volume sliders ─────────────────────────────────────

test('seeds the brightness and volume sliders from the status GET, not a default', async () => {
  const { strip, els } = build({
    routes: defaultRoutes({
      '/api/admin/audio/glasses/status': () =>
        jsonResponse({ lens_display_mode: 'both', lens_brightness: 33, lens_volume: 77 }),
    }),
  });
  await strip.seedInitialState();
  assert.equal(els.brightnessSlider.value, '33');
  assert.equal(els.volumeSlider.value, '77');
});

test('dragging the brightness slider to release posts one request with the new level', async () => {
  const { strip, els, fetchFn } = build();
  strip.init();
  await new Promise((r) => setImmediate(r));
  fetchFn.calls.length = 0;
  els.brightnessSlider._change(80);
  await new Promise((r) => setImmediate(r));
  const call = fetchFn.calls.find((c) => c.url === '/api/admin/audio/glasses/brightness');
  assert.ok(call, 'brightness endpoint was not called');
  assert.equal(call.opts.method, 'POST');
  assert.deepEqual(JSON.parse(call.opts.body), { level: 80 });
  assert.equal(els.brightnessSlider.value, '80', 'slider reflects the server-applied value');
});

test('dragging the volume slider to release posts one request with the new level', async () => {
  const { strip, els, fetchFn } = build();
  strip.init();
  await new Promise((r) => setImmediate(r));
  fetchFn.calls.length = 0;
  els.volumeSlider._change(15);
  await new Promise((r) => setImmediate(r));
  const call = fetchFn.calls.find((c) => c.url === '/api/admin/audio/glasses/volume');
  assert.ok(call, 'volume endpoint was not called');
  assert.deepEqual(JSON.parse(call.opts.body), { level: 15 });
  assert.equal(els.volumeSlider.value, '15');
});

test('one drag-release costs exactly one POST, not one per drag tick', async () => {
  const { strip, els, fetchFn } = build();
  strip.init();
  await new Promise((r) => setImmediate(r));
  fetchFn.calls.length = 0;
  els.brightnessSlider._change(60); // a single "change" event, mirroring one release
  await new Promise((r) => setImmediate(r));
  const calls = fetchFn.calls.filter((c) => c.url === '/api/admin/audio/glasses/brightness');
  assert.equal(calls.length, 1);
});

// ── Live sync via the WS-relayed window event ────────────────────

test('meeting-scribe:lens-display-mode window event updates the active segment', async () => {
  const { strip, els, win } = build();
  strip.init();
  await new Promise((r) => setImmediate(r));
  win._dispatch('meeting-scribe:lens-display-mode', { mode: 'ja' });
  assert.ok(els.segJa._classes.has('active-toggle'));
  assert.ok(!els.segBoth._classes.has('active-toggle'));
});

// ── TTS pause/resume ──────────────────────────────────────────────

test('TTS button posts enabled:false to pause when currently enabled', async () => {
  const { strip, els, fetchFn } = build();
  strip.init(); // seeds enabled: true AND wires the click handler
  await new Promise((r) => setImmediate(r));
  fetchFn.calls.length = 0;
  els.ttsBtn.click();
  await new Promise((r) => setImmediate(r));
  const call = fetchFn.calls.find((c) => c.url === '/api/admin/audio/tts/track');
  assert.ok(call);
  assert.deepEqual(JSON.parse(call.opts.body), { track: 'glasses', enabled: false });
  assert.equal(els.ttsBtn.textContent, 'Resume glasses audio');
});

test('TTS button posts enabled:true to resume when currently paused', async () => {
  const { strip, els, fetchFn } = build({
    routes: defaultRoutes({ '/api/admin/audio/glasses': () => jsonResponse({ enabled: false }) }),
  });
  strip.init(); // seeds enabled: false (paused) AND wires the click handler
  await new Promise((r) => setImmediate(r));
  fetchFn.calls.length = 0;
  els.ttsBtn.click();
  await new Promise((r) => setImmediate(r));
  const call = fetchFn.calls.find((c) => c.url === '/api/admin/audio/tts/track');
  assert.deepEqual(JSON.parse(call.opts.body), { track: 'glasses', enabled: true });
  assert.equal(els.ttsBtn.textContent, 'Pause glasses audio');
});

// ── Lens badge distinctness (via the strip's own refreshLensOnce) ─

test('refreshLensOnce renders idle, stalled, and error distinctly', async () => {
  for (const state of ['idle', 'stalled', 'error']) {
    const { strip, els } = build({
      routes: defaultRoutes({
        '/api/admin/lens/current': () => jsonResponse({ active: true, frame_id: 'f', health: { state } }),
      }),
    });
    await strip.refreshLensOnce();
    assert.equal(els.lensBadge.textContent, { idle: 'Idle', stalled: 'Stalled', error: 'Error' }[state]);
  }
});

// ── Poll gating: body.recording AND tab visible ──────────────────

test('updatePollState does not start polling while idle (not recording)', () => {
  const { strip, timers } = build({ recording: false, visibilityState: 'visible' });
  strip.updatePollState();
  assert.equal(strip.isPolling(), false);
  assert.equal(timers.intervals.length, 0);
});

test('updatePollState starts polling once recording AND visible', () => {
  const { strip, timers } = build({ recording: true, visibilityState: 'visible' });
  strip.updatePollState();
  assert.equal(strip.isPolling(), true);
  assert.equal(timers.intervals.length, 1);
});

test('updatePollState does not poll while recording but the tab is hidden', () => {
  const { strip, timers } = build({ recording: true, visibilityState: 'hidden' });
  strip.updatePollState();
  assert.equal(strip.isPolling(), false);
  assert.equal(timers.intervals.length, 0);
});

test('polling suspends when the tab goes hidden mid-meeting, and resumes when visible again', () => {
  const { strip, doc, timers } = build({ recording: true, visibilityState: 'visible' });
  strip.updatePollState();
  assert.equal(strip.isPolling(), true);
  const firstHandle = timers.intervals[0].handle;

  doc.visibilityState = 'hidden';
  strip.updatePollState();
  assert.equal(strip.isPolling(), false);
  assert.ok(timers.cleared.includes(firstHandle));

  doc.visibilityState = 'visible';
  strip.updatePollState();
  assert.equal(strip.isPolling(), true);
  assert.equal(timers.intervals.length, 2);
});

test('polling suspends when the meeting stops (recording class removed)', () => {
  const { strip, doc, timers } = build({ recording: true, visibilityState: 'visible' });
  strip.updatePollState();
  assert.equal(strip.isPolling(), true);

  doc.body.classList.remove('recording');
  strip.updatePollState();
  assert.equal(strip.isPolling(), false);
  assert.equal(timers.cleared.length, 1);
});

test('updatePollState is idempotent: calling it twice while steady does not restart the interval', () => {
  const { strip, timers } = build({ recording: true, visibilityState: 'visible' });
  strip.updatePollState();
  strip.updatePollState();
  assert.equal(timers.intervals.length, 1, 'a second call in the same state must not open a second interval');
});

test('the data-recording attribute form (popout body-state) also gates polling', () => {
  const { strip, doc, timers } = build({ recording: false, visibilityState: 'visible' });
  doc.body.setAttribute('data-recording', '');
  strip.updatePollState();
  assert.equal(strip.isPolling(), true);
  assert.equal(timers.intervals.length, 1);
});

test('init() wires visibilitychange to updatePollState', async () => {
  const { strip, doc, timers } = build({ recording: true, visibilityState: 'visible' });
  strip.init();
  await new Promise((r) => setImmediate(r));
  assert.equal(strip.isPolling(), true);
  const before = timers.intervals[0].handle;

  doc.visibilityState = 'hidden';
  doc._fire('visibilitychange');
  assert.equal(strip.isPolling(), false);
  assert.ok(timers.cleared.includes(before));
});

// ── Full-size lens lightbox ───────────────────────────────────────
//
// init() wires the thumbnail/close/backdrop/keydown listeners
// synchronously before returning its seeding promise, so every test
// below calls strip.init() (unawaited is fine for the click-wiring
// itself) before exercising the lightbox.

test('clicking the thumbnail opens the lightbox and seeds it from the last-known frame', async () => {
  const { strip, els } = build();
  strip.init();
  await strip.refreshLensOnce(); // seeds lastLensData: frame_id 'f-1', health idle
  els.lensThumb.click();
  assert.equal(els.lightboxOverlay.style.display, 'flex');
  assert.equal(els.lightboxImg.getAttribute('data-frame'), 'f-1');
  assert.equal(els.lightboxBadge.textContent, 'Idle');
});

test('opening the lightbox before any frame has loaded shows the neutral unknown badge, not a guess', () => {
  const { strip, els } = build();
  strip.init();
  els.lensThumb.click();
  assert.equal(els.lightboxOverlay.style.display, 'flex');
  assert.equal(els.lightboxBadge.textContent, 'No signal');
  assert.equal(els.lightboxImg.getAttribute('data-frame'), null);
});

test('the close button closes the lightbox', async () => {
  const { strip, els } = build();
  strip.init();
  await strip.refreshLensOnce();
  els.lensThumb.click();
  assert.equal(els.lightboxOverlay.style.display, 'flex');
  els.lightboxClose.click();
  assert.equal(els.lightboxOverlay.style.display, 'none');
  assert.equal(strip.isLightboxOpen(), false);
});

test('a backdrop click closes the lightbox, a click on the card does not', () => {
  const { strip, els } = build();
  strip.init();
  els.lensThumb.click();
  assert.equal(els.lightboxOverlay.style.display, 'flex');
  els.lightboxOverlay._fireClick({}); // click landed on a child (the card)
  assert.equal(els.lightboxOverlay.style.display, 'flex', 'a click on a child must not close it');
  els.lightboxOverlay._fireClick(els.lightboxOverlay); // click landed on the backdrop itself
  assert.equal(els.lightboxOverlay.style.display, 'none');
  assert.equal(strip.isLightboxOpen(), false);
});

test('Escape closes the lightbox while open', () => {
  const { strip, els, doc } = build();
  strip.init();
  els.lensThumb.click();
  assert.equal(els.lightboxOverlay.style.display, 'flex');
  doc._fire('keydown', { key: 'Escape' });
  assert.equal(els.lightboxOverlay.style.display, 'none');
});

test('a non-Escape keydown does not close the lightbox', () => {
  const { strip, els, doc } = build();
  strip.init();
  els.lensThumb.click();
  doc._fire('keydown', { key: 'Enter' });
  assert.equal(els.lightboxOverlay.style.display, 'flex');
});

test('refreshLensOnce does not touch the lightbox while it is closed', async () => {
  const { strip, els } = build();
  await strip.refreshLensOnce();
  assert.equal(els.lightboxImg.getAttribute('data-frame'), null);
  assert.equal(els.lightboxBadge.textContent, '');
});

test('refreshLensOnce keeps an open lightbox in sync with the strip thumbnail on each tick', async () => {
  const { strip, els } = build({
    routes: defaultRoutes({
      '/api/admin/lens/current': () => jsonResponse({ active: true, frame_id: 'f-2', health: { state: 'flowing' } }),
    }),
  });
  strip.init();
  els.lensThumb.click(); // opens with no data yet (no meeting-scoped info this early)
  await strip.refreshLensOnce();
  assert.equal(els.lightboxImg.getAttribute('data-frame'), 'f-2');
  assert.equal(els.lightboxBadge.textContent, 'Live');
  assert.equal(els.lensImg.getAttribute('data-frame'), 'f-2', 'the strip thumbnail updates from the same fetch');
});

test('updatePollState closes the lightbox when the meeting stops mid-view', () => {
  const { strip, els, doc } = build({ recording: true, visibilityState: 'visible' });
  strip.init();
  strip.updatePollState();
  els.lensThumb.click();
  assert.equal(strip.isLightboxOpen(), true);

  doc.body.classList.remove('recording');
  strip.updatePollState();
  assert.equal(strip.isLightboxOpen(), false);
  assert.equal(els.lightboxOverlay.style.display, 'none');
});

test('updatePollState leaves an open lightbox alone when only the tab (not the meeting) goes hidden', () => {
  const { strip, els, doc } = build({ recording: true, visibilityState: 'visible' });
  strip.init();
  strip.updatePollState();
  els.lensThumb.click();

  doc.visibilityState = 'hidden';
  strip.updatePollState(); // stops polling, meeting is still recording
  assert.equal(strip.isLightboxOpen(), true, 'hiding the tab pauses polling, it must not close the lightbox');
});

// ── Wiring: bootstrap loads (imported in index.js) ────────────────

function readSrc(...parts) {
  return readFileSync(resolve(here, '../..', ...parts), 'utf8');
}

test('scribe/index.js imports the glasses control-bar bootstrap', () => {
  const src = readSrc('static/js/scribe/index.js');
  assert.match(
    src,
    /import\s+["']\.\/features\/control-bar-glasses\.bootstrap\.js["']/,
    'index.js must import features/control-bar-glasses.bootstrap.js or it never runs',
  );
});

test('the bootstrap wires createGlassesStrip against the real DOM/window/fetch', () => {
  const src = readSrc('static/js/scribe/features/control-bar-glasses.bootstrap.js');
  assert.match(src, /import\s*\{\s*createGlassesStrip\s*\}\s*from\s*["']\.\.\/lib\/glasses-strip\.js["']/);
  assert.match(src, /getElementById\(["']glasses-strip["']\)/);
  assert.match(src, /getElementById\(["']glasses-strip-brightness["']\)/, 'must wire the brightness slider');
  assert.match(src, /getElementById\(["']glasses-strip-volume["']\)/, 'must wire the volume slider');
  assert.match(src, /getElementById\(["']glasses-strip-lens-thumb["']\)/, 'must wire the clickable thumbnail');
  assert.match(src, /getElementById\(["']glasses-lens-lightbox["']\)/, 'must wire the lightbox overlay');
  assert.match(src, /strip\.init\(\)/);
  assert.match(src, /strip\.updatePollState\(\)/, 'must re-run poll gating on body.recording flips');
});

test('the control bar markup carries the strip\'s stable ids', () => {
  const html = readSrc('static/index/20-main-scripts.html');
  for (const id of [
    'glasses-strip',
    'glasses-strip-seg-both',
    'glasses-strip-seg-en',
    'glasses-strip-seg-ja',
    'glasses-strip-tts-btn',
    'glasses-strip-brightness',
    'glasses-strip-volume',
    'glasses-strip-lens-thumb',
    'glasses-strip-lens-img',
    'glasses-strip-lens-badge',
    'glasses-lens-lightbox',
    'glasses-lens-lightbox-img',
    'glasses-lens-lightbox-badge',
    'glasses-lens-lightbox-close',
  ]) {
    assert.match(html, new RegExp(`id="${id}"`), `missing id="${id}" in the control-bar markup`);
  }
});

test('_state.css hides the glasses strip outside body.recording', () => {
  const css = readSrc('static/css/src/components/_state.css');
  assert.match(
    css,
    /body:not\(\.recording\):not\(\[data-recording]\)\s*\.glasses-strip\s*\{\s*display:\s*none;/,
    'the recording-visibility cascade for .glasses-strip must live in _state.css',
  );
});
