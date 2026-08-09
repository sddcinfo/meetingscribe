// Tests for the shared live-lens-preview render logic
// (static/js/scribe/lib/lens-preview.js).
//
// Run: node --test tests/js/
//
// Extracted from admin-glasses-card.js's private applyLens/refreshLens so
// the in-meeting control-bar glasses strip can render the identical frame +
// health badge without duplicating fetch/apply logic. These tests lock
// down the two things that actually matter for the operator mid-meeting:
// the badge renders health.state (idle/flowing/stalled/error) distinctly,
// never a raw age, and the image only reassigns `src` when the frame_id
// actually changes (no reflicker on every poll tick).

import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  LENS_BADGE_STATES,
  LENS_BADGE_UNKNOWN,
  applyLensBadge,
  applyLensFrame,
  refreshLensPreview,
} from '../../static/js/scribe/lib/lens-preview.js';

// ── Fakes ──────────────────────────────────────────────────────────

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

function makeImg() {
  const attrs = {};
  return {
    src: '',
    setAttribute(k, v) { attrs[k] = String(v); if (k === 'src') this.src = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; if (k === 'src') this.src = ''; },
  };
}

// ── applyLensBadge ────────────────────────────────────────────────

test('badge renders idle, flowing, stalled, error with distinct classes + labels', () => {
  const badge = makeBadge();
  for (const state of ['idle', 'flowing', 'stalled', 'error']) {
    applyLensBadge(badge, { state });
    assert.equal(badge.textContent, LENS_BADGE_STATES[state].label);
    assert.ok(badge._classes.has(LENS_BADGE_STATES[state].className));
    // Exactly one state class present - the previous tick's class was cleared.
    const otherClasses = Object.values(LENS_BADGE_STATES)
      .map((s) => s.className)
      .filter((c) => c !== LENS_BADGE_STATES[state].className);
    for (const other of otherClasses) assert.ok(!badge._classes.has(other));
  }
});

test('badge falls back to unknown on missing health (no meeting / pre-Part-1d)', () => {
  const badge = makeBadge();
  applyLensBadge(badge, null);
  assert.equal(badge.textContent, LENS_BADGE_UNKNOWN.label);
  assert.ok(badge._classes.has(LENS_BADGE_UNKNOWN.className));
});

test('badge falls back to unknown on an unrecognized state string', () => {
  const badge = makeBadge();
  applyLensBadge(badge, { state: 'something-new' });
  assert.equal(badge.textContent, LENS_BADGE_UNKNOWN.label);
  assert.ok(badge._classes.has(LENS_BADGE_UNKNOWN.className));
});

test('badge switching state removes the prior state class', () => {
  const badge = makeBadge();
  applyLensBadge(badge, { state: 'stalled' });
  assert.ok(badge._classes.has('lens-badge-stalled'));
  applyLensBadge(badge, { state: 'flowing' });
  assert.ok(!badge._classes.has('lens-badge-stalled'));
  assert.ok(badge._classes.has('lens-badge-flowing'));
});

test('applyLensBadge no-ops on a null badge element', () => {
  assert.doesNotThrow(() => applyLensBadge(null, { state: 'idle' }));
});

// ── applyLensFrame ────────────────────────────────────────────────

test('frame sets img src from frame_id and stamps data-frame', () => {
  const img = makeImg();
  applyLensFrame(img, { active: true, frame_id: 'f-123' });
  assert.equal(img.src, '/api/admin/lens/frame/f-123');
  assert.equal(img.getAttribute('data-frame'), 'f-123');
});

test('frame does not reassign src when frame_id is unchanged (no reflicker)', () => {
  const img = makeImg();
  applyLensFrame(img, { active: true, frame_id: 'f-1' });
  img.src = '/api/admin/lens/frame/f-1'; // simulate the browser having loaded it
  const setAttrCalls = [];
  const origSet = img.setAttribute.bind(img);
  img.setAttribute = (k, v) => { setAttrCalls.push(k); origSet(k, v); };
  applyLensFrame(img, { active: true, frame_id: 'f-1' });
  assert.equal(setAttrCalls.length, 0, 'setAttribute must not fire for an unchanged frame_id');
});

test('frame clears img when the meeting is inactive', () => {
  const img = makeImg();
  applyLensFrame(img, { active: true, frame_id: 'f-1' });
  applyLensFrame(img, { active: false, frame_id: null });
  assert.equal(img.getAttribute('src'), null);
  assert.equal(img.getAttribute('data-frame'), null);
});

test('frame clears img on null/no-frame_id data', () => {
  const img = makeImg();
  applyLensFrame(img, { active: true, frame_id: 'f-1' });
  applyLensFrame(img, { active: true, frame_id: null });
  assert.equal(img.getAttribute('src'), null);
});

test('applyLensFrame no-ops on a null img element', () => {
  assert.doesNotThrow(() => applyLensFrame(null, { active: true, frame_id: 'f-1' }));
});

// ── refreshLensPreview ────────────────────────────────────────────

test('refreshLensPreview applies both frame and badge from one fetch', async () => {
  const img = makeImg();
  const badge = makeBadge();
  const fetchFn = async (path) => {
    assert.equal(path, '/api/admin/lens/current');
    return { active: true, frame_id: 'f-9', health: { state: 'flowing' } };
  };
  const data = await refreshLensPreview({ img, badge, fetchFn });
  assert.equal(img.getAttribute('data-frame'), 'f-9');
  assert.equal(badge.textContent, 'Live');
  assert.equal(data.frame_id, 'f-9');
});

test('refreshLensPreview treats a fetch rejection as no data (unknown badge, cleared frame)', async () => {
  const img = makeImg();
  const badge = makeBadge();
  applyLensFrame(img, { active: true, frame_id: 'stale' });
  const fetchFn = async () => { throw new Error('HTTP 401'); };
  await refreshLensPreview({ img, badge, fetchFn });
  assert.equal(img.getAttribute('src'), null);
  assert.equal(badge.textContent, LENS_BADGE_UNKNOWN.label);
});
