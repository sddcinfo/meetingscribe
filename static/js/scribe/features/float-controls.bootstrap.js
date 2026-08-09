// Meeting Scribe - Float controls on the MAIN admin control bar (boot).
//
// Wires the "Float" launcher (#float-btn) and "Float settings" (#float-settings-btn)
// buttons that live in control-row-secondary, so the operator can float directly
// from the main page instead of opening the pop-out. Both installers self-guard:
// installPipFloat no-ops (button stays hidden) when documentPictureInPicture is
// unsupported; installFloatSettings no-ops when its button is absent. The buttons
// sit inside .control-bar, which the pop-out hides, so they are admin-only.

import { installPipFloat } from "./pip-float.js";
import { installFloatSettings } from "./popout-float-settings.js";

// Float needs Document Picture-in-Picture. Gate BOTH controls on support so a
// browser that can't float never shows the launcher OR a settings gear for a
// float it can't open (no dead controls). The buttons ship display:none and are
// revealed by the installers only when reached.
if ("documentPictureInPicture" in window) {
  installPipFloat("float-btn");
  installFloatSettings("float-settings-btn");
}
