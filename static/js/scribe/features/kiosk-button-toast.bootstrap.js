// Meeting Scribe - HDMI kiosk button-toast boot wiring.
//
// Runs only when the body carries ``data-role="kiosk"``. Polls the
// speakerphone state ~1 s so a physical button press flashes a toast on
// the HDMI screen and the privacy badge stays in sync. Visibility of the
// toast/badge is governed by the kiosk cascade in ``components/_state.css``.

import { pollKioskButtonState } from "./kiosk-button-toast.js";

(() => {
  if (typeof document === "undefined") return;
  if (document.body.dataset.role !== "kiosk") return;
  pollKioskButtonState();
  setInterval(pollKioskButtonState, 1000);
})();
