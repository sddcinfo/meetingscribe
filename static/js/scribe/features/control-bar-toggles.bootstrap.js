// Meeting Scribe - Control-row-secondary button handlers (boot).
//
// The compact strip of toggles beneath the primary record-bar:
// #btn-toggle-live → pop-out translation view
// #btn-col-a → show only Language A (via setLangDisplay)
// #btn-col-b → show only Language B (via setLangDisplay)
// #btn-toggle-terminal → lazy-load inline TerminalPanel
//
// Each handler is independent - no shared module-scope state.
//
// Loaded once the admin SPA boot has run so window.TerminalPanel /
// window.refresh hooks are available by the time these listeners
// fire on user input.

import { getLangDisplay, setLangDisplay } from "../lib/lang-display.js";
import { openPopout } from "./popout-window.js";

const API = "";

// ─── "Live" pop-out translation view ────────────────────────
document.getElementById("btn-toggle-live")?.addEventListener("click", (e) => {
  openPopout(e.target);
});

// ─── Column selectors (active meeting) ──────────────────────
// Re-export setLangDisplay under the legacy setColumnMode name so
// the recording-lifecycle import keeps working. New callers should
// import setLangDisplay from ../lib/lang-display.js directly.
export const setColumnMode = setLangDisplay;

document.getElementById("btn-col-a")?.addEventListener("click", () => {
  setLangDisplay(getLangDisplay() === "a" ? "both" : "a");
});

document.getElementById("btn-col-b")?.addEventListener("click", () => {
  setLangDisplay(getLangDisplay() === "b" ? "both" : "b");
});

// ─── Admin "translation + terminal" view ────────────────────
// Toggle the in-flow terminal panel above the transcript (mirrors
// the slide-bar's role). The terminal-panel module is lazy-loaded;
// we stash the instance on window so a second toggle reuses the
// same scrollback buffer.
document.getElementById("btn-toggle-terminal")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  const host = document.getElementById("admin-terminal-host");
  if (!host) return;
  const wasActive = document.body.classList.contains("view-terminal-host-active");

  if (wasActive) {
    document.body.classList.remove("view-terminal-host-active");
    btn.classList.remove("active-toggle");
    if (
      window._adminInlineTerminal &&
      typeof window._adminInlineTerminal.hide === "function"
    ) {
      window._adminInlineTerminal.hide();
    }
    return;
  }

  // Lazy-load + mount on first activation.
  btn.disabled = true;
  try {
    if (!window.TerminalPanel) {
      await new Promise((resolve, reject) => {
        const s = document.createElement("script");
        s.src = "/static/js/terminal-panel.js?v=2";
        s.async = false;
        s.onload = resolve;
        s.onerror = () => reject(new Error("terminal-panel.js failed to load"));
        document.head.appendChild(s);
      });
    }
    if (!window._adminInlineTerminal) {
      const panel = new window.TerminalPanel({
        apiBase: API,
        wsBase: API.replace(/^http/, "ws"),
      });
      await panel.mount();
      window._adminInlineTerminal = panel;
    }
    // Re-parent the panel root into our host container - it may have
    // been auto-inserted near <main> by the panel's mount() fallback.
    const root = window._adminInlineTerminal._root;
    if (root && root.parentNode !== host) {
      host.appendChild(root);
    }
    document.body.classList.add("view-terminal-host-active");
    btn.classList.add("active-toggle");
    window._adminInlineTerminal.show();
  } catch (err) {
    console.warn("terminal toggle failed:", err);
    document.body.classList.remove("view-terminal-host-active");
    btn.classList.remove("active-toggle");
  } finally {
    btn.disabled = false;
  }
});
