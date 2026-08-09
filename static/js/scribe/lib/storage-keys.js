// localStorage / sessionStorage key registry - single source of truth.
//
// Before this module landed, the admin SPA + popout SPA scattered
// localStorage keys as bare string literals across ~10 files, and a
// rename (e.g. `popout_slides_lang` → `popout_slides_language_pair`)
// required hunting every callsite. This registry consolidates every
// key, groups them by feature, freezes the map, and supplies a
// `MIGRATIONS` table for one-line key renames going forward (each
// migration runs once on first access and writes the new key from the
// old value).
//
// Scope of this dedupe (ESM consumers only):
//
// * static/js/scribe/features/popout-spa.js
// * static/js/scribe/features/admin-misc.bootstrap.js
// * static/js/scribe/features/admin-slide-bar.js
// * static/js/scribe/features/meetings-manager.js
// * static/js/scribe/features/settings-panel.js
//
// Deliberately excluded (classic scripts that can't import an ESM):
//
// * static/js/popout-layout-storage.js (key: popout_layout_v2 - kept
// as a file-local `KEY` const; the IIFE pattern there predates the
// ESM migration. Aligned with EXTERNAL.popout.layoutV2 below.)
// * static/js/guest-app.js (keys: guest_*) - captive-HTTP guest UI
// * static/js/reader-app.js (keys: reader_newestFirst, scribe_text_scale)
// * static/js/how-it-works.js (keys: LANG_STORAGE_KEY internal)
// * static/js/terminal-panel.js (keys: terminal_* via its own LS object)
//
// Migrating those to ESM is a separate follow-up; their keys are
// noted in the registry as `EXTERNAL` so we don't accidentally
// re-mint a collision.

/** @type {Readonly<Record<string, Readonly<Record<string, string>>>>} */
export const KEYS = Object.freeze({
  popout: Object.freeze({
    layoutV2: "popout_layout_v2",
    direction: "popout_direction",
    langMode: "popout_lang_mode",
    slidesLang: "popout_slides_lang",
    slidePaneRatio: "popout_slide_pane_ratio",
    // `popout_slide_idx_${deckId}` - parameterized. Build via
    // `slideIdxForDeck(deckId)` below instead of inlining the prefix.
  }),
  admin: Object.freeze({
    transcriptDirection: "scribe_transcript_direction",
    meetingsTab: "meetings_tab",
    settingsLastTab: "scribe.settings.last_tab",
    slideBarHeightVh: "admin_slide_bar_height_vh",
    slideSplitFlex: "admin_slide_split_flex",
    terminalFontSize: "terminal_font_size",
  }),
  scribe: Object.freeze({
    // Shared between admin SPA and the classic reader-app/popout. The
    // popout's text-scale slider in the header writes this; the reader
    // page reads it. Same physical key in localStorage.
    textScale: "scribe_text_scale",
  }),
  // Read-only listing of keys owned by classic-script consumers so a
  // rename in EXTERNAL doesn't silently collide here. Update when
  // those files migrate to ESM and join the active registry.
  EXTERNAL: Object.freeze({
    guest: Object.freeze({
      langFilter: "guest_langFilter",
      newestFirst: "guest_newestFirst",
      listenLang: "guest_listenLang",
      listenMode: "guest_listenMode",
      listenModeV2: "guest_listenMode_v2",
      listenOn: "guest_listenOn",
      listenSpeed: "guest_listenSpeed",
    }),
    reader: Object.freeze({
      newestFirst: "reader_newestFirst",
    }),
    terminal: Object.freeze({
      visible: "terminal_visible",
      height: "terminal_height",
      sessionName: "terminal_session_name",
      fontSize: "terminal_font_size", // also referenced from settings-panel as admin.terminalFontSize
    }),
  }),
});

/** Parameterized key - the popout slide-index store is keyed by deck
 * id so a deck swap doesn't bleed last-slide state across decks. */
export function slideIdxForDeck(deckId) {
  return `popout_slide_idx_${deckId}`;
}

/** Future renames go here. Entries: `{ oldKey, newKey }`. On first
 * read of the new key, if it's absent but the old key is present,
 * copy over and remove the old. Idempotent. Empty today. */
const MIGRATIONS = Object.freeze([
  // { oldKey: "popout_slides_lang", newKey: "popout_slides_language_pair" },
]);

let _migrationsRun = false;

/** Run pending localStorage migrations exactly once per page load.
 * Called automatically the first time any registry consumer reads,
 * but safe to call explicitly during boot if a consumer needs to
 * guarantee migrations have settled before reading. */
export function runMigrations() {
  if (_migrationsRun) return;
  _migrationsRun = true;
  try {
    for (const m of MIGRATIONS) {
      if (
        localStorage.getItem(m.newKey) === null &&
        localStorage.getItem(m.oldKey) !== null
      ) {
        localStorage.setItem(m.newKey, localStorage.getItem(m.oldKey));
        localStorage.removeItem(m.oldKey);
      }
    }
  } catch {
    // localStorage may be blocked (private mode, quota); skip.
  }
}
