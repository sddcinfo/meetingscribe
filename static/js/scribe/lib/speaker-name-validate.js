// Meeting Scribe - speaker-name validation.
//
// Single source of truth for "is this a valid display name for a
// speaker rename" between the two rename UIs (in-place row inside
// showSpeakerModal + standalone openSpeakerRenameModal). Mirrors the
// server-side rules in routes/speaker.py:_validate_speaker_name so a
// 422 is never the first signal something is wrong - validate locally
// before any optimistic mutation and the round-trip can be skipped.
//
// Returns `null` when the name is valid, or a short human-readable
// error string when it's not.

export const MAX_SPEAKER_NAME_LEN = 64;

// Control characters (C0 + DEL).
const _CONTROL_RE = /[\x00-\x1F\x7F]/;
const _PLACEHOLDER_RE = /^\s*Speaker\s+(\d+)\s*$/;

/**
 * @param {string} name
 * @param {number|string|null} [targetClusterId] - when set, a
 * placeholder-style name like "Speaker 7" is allowed only if 7
 * matches this cluster id; otherwise it would collide with the
 * server-side normalizer regex.
 * @returns {string|null}
 */
export function validateSpeakerName(name, targetClusterId = null) {
  if (typeof name !== "string") return "Name required";
  const trimmed = name.trim();
  if (!trimmed) return "Name required";
  if (trimmed.length > MAX_SPEAKER_NAME_LEN) {
    return `Name too long (max ${MAX_SPEAKER_NAME_LEN} chars)`;
  }
  if (_CONTROL_RE.test(trimmed)) return "Name contains control characters";
  if (trimmed.includes("<") || trimmed.includes(">")) {
    return "Name may not contain < or >";
  }
  const m = _PLACEHOLDER_RE.exec(trimmed);
  if (m) {
    const requested = parseInt(m[1], 10);
    if (
      targetClusterId !== null &&
      targetClusterId !== undefined &&
      Number(targetClusterId) !== requested
    ) {
      return `Name "${trimmed}" collides with another cluster placeholder`;
    }
  }
  return null;
}
