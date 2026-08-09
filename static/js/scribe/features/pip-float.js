// Meeting Scribe - Document Picture-in-Picture "Float" launcher.
//
// Opens /reader?float=1 in a Chrome Document PiP window: a chrome-free,
// always-on-top caption float over the presenter's other apps. Extracted from
// the pop-out runtime so the MAIN admin page can launch the float directly
// (the operator no longer has to open the pop-out just to float).
//
// Geometry comes from the saved float config (float_width/height; portrait by
// default) so the operator can make the float a narrow vertical strip. Width/
// height changes broadcast on `scribe-float-config` resize the open float live.
// Font size / styling are owned by the float config and applied inside the
// reader (reader-app.js _applyFloatConfig), so no text-scale bridging is needed.

const API = '';
// Fallback only if /api/float/config can't be fetched; matches the server
// defaults in float_config.py (portrait).
const _DEFAULT_W = 360;
const _DEFAULT_H = 680;

export function installPipFloat(btnId = 'float-btn') {
  const pipBtn = document.getElementById(btnId);
  // Reveal the button only on browsers that can actually float - otherwise it
  // stays hidden (the markup ships it display:none) so there's no dead control.
  if (!pipBtn || !('documentPictureInPicture' in window)) return;
  pipBtn.style.display = '';

  let pipWin = null;
  let geomChan = null;
  // Closing the host page closes the float too (no orphan PiP window).
  window.addEventListener('pagehide', () => { try { pipWin?.close(); } catch { /* gone */ } });

  pipBtn.addEventListener('click', async () => {
    if (pipWin) { pipWin.close(); pipWin = null; pipBtn.textContent = 'Float'; return; }
    try {
      // Size from saved config (portrait by default); fall back to the portrait
      // constants if the config fetch fails.
      let w = _DEFAULT_W;
      let h = _DEFAULT_H;
      try {
        const cr = await fetch(`${API}/api/float/config`);
        if (cr.ok) {
          const c = await cr.json();
          if (typeof c.float_width === 'number') w = c.float_width;
          if (typeof c.float_height === 'number') h = c.float_height;
        }
      } catch { /* keep portrait defaults */ }
      pipWin = await documentPictureInPicture.requestWindow({ width: w, height: h });

      // Resize the open float live when width/height change in Float settings.
      try {
        geomChan = new BroadcastChannel('scribe-float-config');
        geomChan.onmessage = (ev) => {
          const c = ev.data;
          if (pipWin && c && typeof c.float_width === 'number' && typeof c.float_height === 'number') {
            try { pipWin.resizeTo(c.float_width, c.float_height); } catch { /* resize blocked */ }
          }
        };
      } catch { geomChan = null; }

      const iframe = pipWin.document.createElement('iframe');
      iframe.src = `${API || location.origin}/reader?float=1`;  // float: chrome off
      iframe.style.cssText = 'width:100%;height:100%;border:none;margin:0;padding:0;display:block';
      // Dark base so there's no white flash before the iframe paints (a PiP
      // window can't be transparent; the reader body is dark in float mode).
      pipWin.document.body.style.cssText = 'margin:0;padding:0;overflow:hidden;height:100vh;background:#14161b';
      pipWin.document.documentElement.style.cssText = 'height:100%';
      pipWin.document.body.appendChild(iframe);
      pipBtn.textContent = 'Unfloat';

      pipWin.addEventListener('pagehide', () => {
        pipBtn.textContent = 'Float';
        pipWin = null;
        try { geomChan?.close(); } catch { /* already closed */ }
        geomChan = null;
      });
    } catch (err) {
      console.warn('PiP float failed:', err);
    }
  });
}
