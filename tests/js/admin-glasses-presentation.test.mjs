// Tests for the presentation-mode toggle wiring in
// static/js/admin-glasses-card.js.
//
// admin-glasses-card.js is a classic script (no exports, loaded via a plain
// <script src> tag - see static/index/20-main-scripts.html), so its logic
// cannot be imported and driven the way glasses-strip.js's
// dependency-injected core is (tests/js/glasses-strip.test.mjs). These are
// structural source assertions, the same convention
// tests/js/status-poll-xss-guard.test.mjs uses for another classic script:
// they lock in the version-guard comparison and the
// disabled-when-unavailable behavior so a refactor can't silently drop
// either, without requiring a DOM harness for a script that owns none of
// its own dependency injection.
//
// Run: node --test tests/js/

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));
const CARD_SRC = readFileSync(resolve(here, '../../static/js/admin-glasses-card.js'), 'utf8');
const PANEL_SRC = readFileSync(resolve(here, '../../static/index/10-panels.html'), 'utf8');

test('the glasses card markup carries the presentation-mode toggle and its hint', () => {
  assert.match(PANEL_SRC, /class="glasses-presentation-toggle"/);
  assert.match(PANEL_SRC, /class="glasses-presentation-help/);
});

test('the toggle is disabled when presentation_available is false', () => {
  assert.match(
    CARD_SRC,
    /presentationToggle\.disabled\s*=\s*!available/,
    'the checkbox must be disabled whenever the payload reports presentation_available: false',
  );
});

test('a stale (older) presentation_version is never applied over a newer one', () => {
  assert.match(
    CARD_SRC,
    /presentationVersionApplied\s*!==\s*null\s*&&\s*data\.presentation_version\s*<\s*presentationVersionApplied/,
    'the version guard must compare the incoming payload version against the last-applied floor before touching the checkbox',
  );
});

test('a successful POST advances the tracked version from the response, not the next poll', () => {
  assert.match(
    CARD_SRC,
    /presentationVersionApplied\s*=\s*body\.version/,
    'the POST response version must raise the guard floor immediately, so an in-flight stale refresh cannot win the race',
  );
});

test('the toggle posts to the presentation endpoint and reverts the checkbox on failure', () => {
  assert.match(CARD_SRC, /\/api\/admin\/audio\/glasses\/presentation/);
  assert.match(
    CARD_SRC,
    /presentationToggle\.checked\s*=\s*prior/,
    'a failed POST must revert the checkbox to its prior (pre-toggle) state',
  );
});
