// Meeting Scribe - in-meeting glasses control strip (boot).
//
// Wires the real DOM/window/fetch into scribe/lib/glasses-strip.js's
// testable core. Self-guards on the strip's root container so a page
// without it (e.g. a stripped-down build) no-ops cleanly, matching
// control-bar-toggles.bootstrap.js's independent-handler shape.
//
// The strip itself (#glasses-strip) is meeting-scoped: hidden outside
// body.recording by the cascade in css/src/components/_state.css.
// meeting-controls.js / recording-lifecycle.js toggle that class
// directly (no dispatched event), so this file observes body's class
// attribute and re-runs the poll-gating decision on every flip - the
// same MutationObserver-gated-polling shape sp325-wideband.bootstrap.js
// already uses for its own popover-visibility gate.
//
// The full-size lens lightbox (#glasses-lens-lightbox) is a separate
// fixed-viewport overlay elsewhere in the DOM (same placement pattern
// as #modal-overlay), not nested under the strip root - but its
// open/close/backdrop/Escape/poll-reuse logic all lives in
// createGlassesStrip, so this file just hands the real elements in.

import { createGlassesStrip } from "../lib/glasses-strip.js";

const root = document.getElementById("glasses-strip");

if (root) {
  const strip = createGlassesStrip(
    {
      segBoth: document.getElementById("glasses-strip-seg-both"),
      segEn: document.getElementById("glasses-strip-seg-en"),
      segJa: document.getElementById("glasses-strip-seg-ja"),
      ttsBtn: document.getElementById("glasses-strip-tts-btn"),
      brightnessSlider: document.getElementById("glasses-strip-brightness"),
      volumeSlider: document.getElementById("glasses-strip-volume"),
      lensImg: document.getElementById("glasses-strip-lens-img"),
      lensBadge: document.getElementById("glasses-strip-lens-badge"),
      lensThumb: document.getElementById("glasses-strip-lens-thumb"),
      lightboxOverlay: document.getElementById("glasses-lens-lightbox"),
      lightboxImg: document.getElementById("glasses-lens-lightbox-img"),
      lightboxBadge: document.getElementById("glasses-lens-lightbox-badge"),
      lightboxClose: document.getElementById("glasses-lens-lightbox-close"),
    },
    {
      doc: document,
      win: window,
      fetchFn: (path, opts) => fetch(path, opts),
    },
  );

  strip.init();

  const bodyObserver = new MutationObserver(() => strip.updatePollState());
  bodyObserver.observe(document.body, {
    attributes: true,
    attributeFilter: ["class", "data-recording"],
  });
}
