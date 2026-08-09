// WebSocket URL helpers - single source of truth.
//
// Before this module landed, four ESM bundles each inlined the same
// `WS_PROTO = location.protocol === 'https:' ? 'wss:' : 'ws:'` ternary
// and built `${WS_PROTO}//${location.host}${path}` by hand. Identical
// shape, copy-pasted, in:
//
// * static/js/scribe/features/popout-spa.js
// * static/js/scribe/features/view-only-ws.js
// * static/js/scribe/features/audio-pipeline.js
// * static/js/scribe/features/admin-boot.js
//
// All four now import `wsUrl(path)` from here. Same behavior, one
// place to update when (e.g.) we add HTTP/3 WS, factor in a port-
// translation layer, or otherwise tweak the URL shape.
//
// Deliberately excluded from this dedupe: `static/js/guest-app.js` and
// `static/js/reader-app.js`. Both are classic scripts (loaded via
// `<script>` tags, not ES modules) and both compute their own
// `WS_HOST = window.__SCRIBE_WS_OVERRIDE || location.host` so the
// captive-HTTP portal can route guest pages back to the HTTPS WS
// backend at the AP IP. Migrating those pages to ESM is tracked as a
// separate follow-up; until then they keep their inline ternary +
// override path.

export function wsProto() {
  return location.protocol === "https:" ? "wss:" : "ws:";
}

export function wsUrl(path) {
  return `${wsProto()}//${location.host}${path}`;
}
