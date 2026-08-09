// Meeting Scribe - Modal system (bootstrap).
//
// Stamps the five window-contract surfaces consumed by slide-viewer.js
// and terminal-panel.js. Modal markup strings no longer use inline
// ``onclick="closeModal()"`` (the page CSP blocks inline handlers -
// see middlewares.py); they use ``data-modal-close`` /
// ``data-modal-open`` attributes driven by the delegated overlay
// listener in modal-system.js instead.

import {
  alertDialog,
  closeAllModals,
  closeModal,
  confirmDialog,
  promptDialog,
} from "./modal-system.js";

window.alertDialog = alertDialog;
window.confirmDialog = confirmDialog;
window.promptDialog = promptDialog;
window.closeAllModals = closeAllModals;
// ``closeModal`` stays on window as a documented contract surface
// (asserted by tests/browser/test_admin_spa_boot.py) for any
// out-of-bundle page that needs to dismiss the active modal.
window.closeModal = closeModal;
