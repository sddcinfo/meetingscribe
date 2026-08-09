// Meeting Scribe - shared live-lens-preview render logic.
//
// Extracted so both the settings-panel glasses card
// (admin-glasses-card.js, a classic script with its own private
// applyLens/refreshLens) and the in-meeting control-bar glasses strip
// (scribe/lib/glasses-strip.js) can render the identical frame + health
// badge from GET /api/admin/lens/current without duplicating the
// fetch/apply logic. Pure DOM-application functions plus one small
// async orchestration wrapper - no polling/timer ownership here, since
// the two surfaces gate their own poll cadence very differently
// (settings card: mode === "settings"; control-bar strip: body.recording
// AND tab visible).
//
// health.state (Part 1d) is one of "idle" | "flowing" | "stalled" |
// "error". The badge renders that STATE, never a raw last_delivered_ts
// age, so a quiet meeting reads as idle rather than a false stall. A
// missing/unrecognized state (no health yet, or the endpoint predates
// Part 1d) renders as the neutral "unknown" badge rather than guessing.

export const LENS_BADGE_STATES = {
  idle: { label: "Idle", className: "lens-badge-idle" },
  flowing: { label: "Live", className: "lens-badge-flowing" },
  stalled: { label: "Stalled", className: "lens-badge-stalled" },
  error: { label: "Error", className: "lens-badge-error" },
};

export const LENS_BADGE_UNKNOWN = { label: "No signal", className: "lens-badge-unknown" };

const ALL_BADGE_CLASSES = [
  ...Object.values(LENS_BADGE_STATES).map((s) => s.className),
  LENS_BADGE_UNKNOWN.className,
];

function resolveBadge(health) {
  const state = health && typeof health.state === "string" ? health.state : null;
  return (state && LENS_BADGE_STATES[state]) || LENS_BADGE_UNKNOWN;
}

/**
 * Render a health record's derived state onto a badge element.
 * @param {{textContent: string, classList: object}|null} badgeEl
 * @param {{state?: string}|null} health
 */
export function applyLensBadge(badgeEl, health) {
  if (!badgeEl) return;
  const { label, className } = resolveBadge(health);
  badgeEl.textContent = label;
  for (const c of ALL_BADGE_CLASSES) badgeEl.classList.remove(c);
  badgeEl.classList.add(className);
}

/**
 * Point an <img> at the current lens frame, only reassigning `src` when
 * the frame_id actually changed (avoids reflicker on every poll tick).
 * @param {{getAttribute: Function, setAttribute: Function, removeAttribute: Function, src: string}|null} imgEl
 * @param {{active?: boolean, frame_id?: string|null}|null} data
 */
export function applyLensFrame(imgEl, data) {
  if (!imgEl) return;
  const frameId = data && data.active !== false ? data.frame_id : null;
  if (!frameId) {
    imgEl.removeAttribute("src");
    imgEl.removeAttribute("data-frame");
    return;
  }
  if (imgEl.getAttribute("data-frame") !== frameId) {
    imgEl.setAttribute("data-frame", frameId);
    imgEl.src = "/api/admin/lens/frame/" + encodeURIComponent(frameId);
  }
}

/**
 * One fetch-and-apply cycle: GET /api/admin/lens/current, then apply the
 * frame + badge. `fetchFn` is an already-authed JSON fetcher (path) ->
 * Promise<data>, matching the caller's own auth/error conventions - this
 * module does not know or care how the caller authenticates.
 * @param {{img: object|null, badge: object|null, fetchFn: (path: string) => Promise<any>}} args
 */
export async function refreshLensPreview({ img, badge, fetchFn }) {
  let data = null;
  try {
    data = await fetchFn("/api/admin/lens/current");
  } catch {
    data = null;
  }
  applyLensFrame(img, data);
  applyLensBadge(badge, data ? data.health : null);
  return data;
}
