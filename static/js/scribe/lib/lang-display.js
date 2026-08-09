// Meeting Scribe - unified language-display state.
//
// One source of truth for "which transcript columns are showing"
// across the admin SPA and the popout window. Mode is one of:
//
// "both" - show both Language A and Language B columns (default)
// "a" - show only Language A
// "b" - show only Language B
//
// Phase 2 of the unification (current): setLangDisplay() writes the
// `data-lang-display` body attribute and updates the admin toggle
// buttons (`#btn-col-a` / `#btn-col-b` `.active-toggle`) and popout
// toggle buttons (`.popout-lang-btn .active`). CSS targets only the
// data attribute - the legacy class set (`show-only-*`,
// `lang-mode-*-only`) has been retired from the stylesheets.
// For safety we still STRIP any stale legacy classes the body may
// inherit from older storage / bookmarklets so old CSS in a cached
// page-cache copy can't shadow the new selectors.

const VALID_MODES = new Set(["both", "a", "b"]);
const STALE_LEGACY_CLASSES = [
  "show-only-a",
  "show-only-b",
  "lang-mode-both",
  "lang-mode-a-only",
  "lang-mode-b-only",
];
// localStorage key for persisting the operator's column-display
// choice across admin page reloads. Without persistence, a reload
// mid-meeting (e.g. operator hits F5 after uploading a slide deck)
// would lose the English-only single-column choice the start-of-
// meeting default established. The popout uses its own
// KEYS.popout.langMode key; this one is admin-scoped so the two
// surfaces stay independent.
const STORAGE_KEY = "scribe.admin.lang_display";

/** Current mode. Falls back to "both" when the attribute is absent. */
export function getLangDisplay() {
  const attr = document.body.getAttribute("data-lang-display");
  return VALID_MODES.has(attr) ? attr : "both";
}

/** Read the persisted admin column-display choice, or `null` when
 * the operator has never explicitly picked. */
export function getStoredLangDisplay() {
  try {
    const v = localStorage.getItem(STORAGE_KEY);
    return VALID_MODES.has(v) ? v : null;
  } catch {
    return null;
  }
}

/** Apply a mode. Idempotent. Invalid input is a no-op.
 *
 * When ``persist`` is true (default) the choice is written to
 * localStorage so an admin reload restores it. Set ``persist:false``
 * for implicit transitions (e.g. the cleanup pass at meeting end)
 * where the operator hasn't actually expressed an intent. */
export function setLangDisplay(mode, { persist = true } = {}) {
  if (!VALID_MODES.has(mode)) return;

  document.body.setAttribute("data-lang-display", mode);
  // Strip any leftover legacy classes so a stale class doesn't
  // shadow the new attribute-keyed CSS.
  document.body.classList.remove(...STALE_LEGACY_CLASSES);

  if (persist) {
    try {
      localStorage.setItem(STORAGE_KEY, mode);
    } catch {
      // localStorage may be unavailable in restricted contexts; the
      // attribute itself is still set, so the UI works for this session.
    }
  }

  _syncButtonState(mode);
}

function _syncButtonState(mode) {
  // Admin column-toggle buttons (#btn-col-a / #btn-col-b) live in
  // the secondary control row. The popout's #popout-lang-* buttons
  // live in the popout header. Both surfaces are present in the
  // same SPA bundle but only one is visible per window - querying
  // both is cheap and keeps the helper a single source of truth.
  const adminBtnA = document.getElementById("btn-col-a");
  const adminBtnB = document.getElementById("btn-col-b");
  if (adminBtnA) adminBtnA.classList.toggle("active-toggle", mode === "a");
  if (adminBtnB) adminBtnB.classList.toggle("active-toggle", mode === "b");

  document.querySelectorAll(".popout-lang-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.mode === mode);
  });
}
