// Lock in the XSS fix for static/js/scribe/features/status-poll.js.
//
// The status poll repaints the backend-detail + system-resources panels
// every 2s while recording. Several interpolated fields come from the
// backend response unmodified - model name, service URL, error detail,
// status string, container name. Before the fix at 2026-05-22 they were
// written via raw template-literal innerHTML, which would have rendered
// HTML if an upstream payload ever contained `<` (untrusted strings in
// error detail are the realistic risk).
//
// This test asserts each of those fields is escaped via the canonical
// `esc()` helper at the file's *innerHTML* sites. Interpolations in
// textContent paths (status-line on auth failure / waiting banner) are
// already safe - the browser treats textContent as plain text.
//
// The project-wide `scripts/ci_local.py` XSS guard catches new innerHTML
// interpolations across all of static/js/; this file is the file-
// specific tripwire for status-poll, so any regression that drops esc()
// on one of the named fields fails fast with a clear error.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));
const SRC = readFileSync(
  resolve(here, '../../static/js/scribe/features/status-poll.js'),
  'utf8',
);

// Required esc()-wrapped occurrences at innerHTML sites. Each entry
// is the substring we expect to find verbatim in the source. Missing
// any one of these means an interpolation went raw - the regression
// the 2026-05-22 fix closed.
const REQUIRED_ESC_OCCURRENCES = [
  '${esc(d.model)}',
  '${esc(d.url)}',
  '${esc(d.detail)}',
  '${esc(c.name)}',
  // d.status is interpolated inside a fallback expression
  // (`d.status || 'unknown'`). Either the wrapped form OR a literal
  // 'unknown' is fine - the only risk is a server-driven d.status.
  '${esc(d.status || \'unknown\')}',
];

test('status-poll escapes every untrusted innerHTML interpolation', () => {
  for (const needle of REQUIRED_ESC_OCCURRENCES) {
    assert.ok(
      SRC.includes(needle),
      `status-poll.js is missing required \`${needle}\`. ` +
        `Untrusted server strings interpolated into innerHTML must be ` +
        `escaped via the canonical esc() helper (see static/js/scribe/lib/escape.js).`,
    );
  }
});

test('status-poll imports esc from the canonical helper', () => {
  assert.match(
    SRC,
    /import\s*\{[^}]*\besc\b[^}]*\}\s*from\s*["']\.\.\/lib\/escape\.js["']/,
    'status-poll.js must import { esc } from "../lib/escape.js" - the ' +
      'project-canonical HTML-escape helper. A local reimplementation ' +
      'or a different path indicates drift.',
  );
});

// Positive-presence + canonical-import are sufficient. The
// project-wide CI grep guard (scripts/ci_local.py) catches any new
// innerHTML site that drops esc() across all of static/js/ - no
// per-file belt-and-suspenders test needed.
