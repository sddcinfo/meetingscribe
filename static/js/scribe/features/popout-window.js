// Meeting Scribe - pop-out window opener.
//
// `openPopout(btnEl, meetingId)` spawns (or re-focuses) a SINGLE
// popout tab at `?popout=view#meeting/<id>&tabId=<uuid>` - the
// popout's bootstrap reads the hash to take ownership of its own
// session storage so it can't reattach to the inline admin tab's
// tmux session.
//
// Single-window contract: there is at most one live popout per
// parent admin tab. A second click on Pop-out focuses the existing
// window. `noopener` is intentionally NOT used: with it set,
// `window.open` returns null and we can't track `.closed`, so the
// dedup falls open and a second click spawns a fresh tab. Origin
// is the same in both tabs so the security delta is minimal -
// `window.opener` is the parent admin tab.

let _livePopout = null;
let _livePopoutCheckTimer = null;

export function openPopout(btnEl, meetingId) {
  if (_livePopout && !_livePopout.closed) {
    try { _livePopout.focus(); } catch {}
    if (btnEl) btnEl.classList.add("active-toggle");
    return;
  }
  // Mint a fresh per-tab id for the popout's terminal (if it ever
  // attaches one) so it can't reattach to the inline admin tab's
  // tmux session and clip its viewport. Three layers of isolation:
  // 1. URL hash carries an explicit tabId - the popout's bootstrap
  // writes this into its own sessionStorage BEFORE first attach,
  // overriding any storage that did leak.
  // 2. terminal-panel.js's own _resolveTabSessionId() generates a
  // fresh UUID on first load if neither layer above provided one.
  const tabId =
    (crypto.randomUUID && crypto.randomUUID().replace(/-/g, "")) ||
    ("t" + Math.random().toString(36).slice(2) + Date.now().toString(36)).slice(0, 40);
  const meetingHash = meetingId ? `meeting/${meetingId}` : "";
  const hashParts = [meetingHash, `tabId=${tabId}`].filter(Boolean);
  const hash = hashParts.length ? `#${hashParts.join("&")}` : "";
  // Named target ("scribe-popout") so a second open call from a
  // reload of the parent tab re-uses the same browser tab if it's
  // still alive. This is the secondary line of defense against
  // duplicate windows (the primary is the `_livePopout` cache above).
  // Maximize: hand the popout as much of the operator's monitor as
  // Chrome will give us (full available width/height, anchored
  // top-left). This is the "auto-maximize" behavior the operator
  // expects - a presentation surface that fills the screen without
  // a manual drag-resize after every open.
  _livePopout = window.open(
    `${location.origin}${location.pathname}?popout=view${hash}`,
    "scribe-popout",
    `popup,left=0,top=0,width=${window.screen.availWidth},height=${window.screen.availHeight},menubar=no,toolbar=no,location=no,status=no`,
  );
  if (btnEl) btnEl.classList.add("active-toggle");
  if (!_livePopout) return;
  if (_livePopoutCheckTimer) clearInterval(_livePopoutCheckTimer);
  _livePopoutCheckTimer = setInterval(() => {
    if (_livePopout?.closed) {
      clearInterval(_livePopoutCheckTimer);
      _livePopoutCheckTimer = null;
      _livePopout = null;
      if (btnEl) btnEl.classList.remove("active-toggle");
    }
  }, 1000);
}
