// Meeting Scribe - Speaker review (pure module).
//
// Three related public functions for the speaker-detail review surface:
//
// findSpeakerSegments(speakerName, store)
// → returns all events in `store.segments` matching the given
// speaker name (by identity, display_name, cluster id from
// the registry, or the `Speaker N` numeric pattern).
//
// showSpeakerModal(speakerName, color, segments, meetingId, hooks)
// → mounts the "click a speaker, see all their segments" modal.
// hooks = { store, onSpeakerRegistryChanged }
// The rename flow inside the modal writes through to the
// speaker registry, posts to `/api/meetings/<mid>/events/<sid>/speaker`,
// and calls `onSpeakerRegistryChanged()` so the transcript +
// detected-speakers strip repaint.
//
// renderSpeakerTimeline(speakerLanes, durationMs, speakers, meetingId, hooks)
// → paints the per-speaker horizontal timeline above the
// transcript in review mode. Clicking a lane label opens the
// speaker modal; clicking a block (or empty track area) seeks
// the audio + scrolls the transcript to the matching row.
//
// Bottom-up topology: every dep is either imported from another pure
// module (esc / formatTime / speaker-registry primitives / audio-player /
// modal-system / meeting-url), a window-contract read
// (`window.audioPlayer`), or passed in via the `hooks.store` /
// `hooks.onSpeakerRegistryChanged` parameters.

import { esc } from "../lib/escape.js";
import { formatTime } from "../lib/time-format.js";
import { _enc, _meetingsUrl } from "../lib/meeting-url.js";
import { getSpeakerColor } from "../lib/speaker-palette.js";
import { validateSpeakerName } from "../lib/speaker-name-validate.js";
import {
  _speakerRegistry,
  getSpeakerDisplayName,
  getSpeakerSeqIndex,
  renameSpeaker,
  resetSpeakerRegistryFromServer,
} from "./speaker-registry.js";
import { SEEK_LEADIN_MS } from "./audio-player.js";
import { showModal, closeModal } from "./modal-system.js";

/**
 * Targeted rollback after a failed rename: re-fetch the canonical
 * speakers list from the server, rebuild the registry, and walk the
 * in-memory store restoring speaker identities. The caller then
 * invokes its onSpeakerRegistryChanged hook to repaint the
 * detected-speakers strip + transcript labels. Lane labels and
 * modal titles are NOT touched here because the new rename
 * lifecycle defers those mutations until success, so on failure
 * they're already in their canonical pre-rename state.
 */
async function _refreshFromServerAfterRenameFailure(mid, store) {
  if (!mid) return;
  try {
    const resp = await fetch(_meetingsUrl(mid, `/speakers`));
    if (!resp.ok) return;
    const { speakers } = await resp.json();
    resetSpeakerRegistryFromServer(speakers || []);
    if (store?.segments) {
      for (const [, ev] of store.segments) {
        const s = (ev.speakers || [])[0];
        if (s && s.cluster_id != null) {
          const canonical = getSpeakerDisplayName(s.cluster_id);
          s.identity = canonical;
          s.display_name = canonical;
        }
      }
    }
  } catch (e) {
    console.warn("rename rollback failed", e);
  }
}

export function findSpeakerSegments(speakerName, store) {
  // Resolve the speakerName back to a cluster_id via the display registry
  // so we also catch entries whose speakers[0].display_name was never
  // populated (older journals).
  let targetClusterId = null;
  for (const [cid, entry] of _speakerRegistry.clusters) {
    if (entry?.displayName === speakerName) {
      targetClusterId = cid;
      break;
    }
    if (!entry?.displayName && `Speaker ${entry?.seqIndex}` === speakerName) {
      targetClusterId = cid;
      break;
    }
  }
  const nameMatch = speakerName.match(/^Speaker (\d+)$/);
  const nameClusterStr = nameMatch ? nameMatch[1] : null;

  const out = [];
  for (const ev of store.segments.values()) {
    const s = ev.speakers?.[0];
    if (!s) {
      // Attributed elsewhere (e.g. just the display name from finalize)
      if ((ev.speaker_name || ev.display_name) === speakerName) out.push(ev);
      continue;
    }
    if (s.identity === speakerName || s.display_name === speakerName) {
      out.push(ev);
      continue;
    }
    if (targetClusterId != null && s.cluster_id === targetClusterId) {
      out.push(ev);
      continue;
    }
    if (nameClusterStr && String(s.cluster_id) === nameClusterStr) {
      out.push(ev);
      continue;
    }
  }
  out.sort((a, b) => (a.start_ms || 0) - (b.start_ms || 0));
  return out;
}

export function showSpeakerModal(speakerName, speakerColor, segments, meetingId, hooks = {}) {
  const { store, onSpeakerRegistryChanged } = hooks;
  const _onChanged = onSpeakerRegistryChanged || (() => {});

  const totalSegs = segments.length;
  const totalMs = segments.reduce((s, e) => s + (e.end_ms - e.start_ms), 0);
  const totalSec = Math.round(totalMs / 1000);
  const languages = [...new Set(segments.map((e) => e.language).filter((l) => l !== "unknown"))];
  const mid = meetingId || window.audioPlayer?.meetingId || "";

  const segHtml = segments
    .map((e, i) => {
      const time = formatTime(e.start_ms);
      const lang =
        e.language !== "unknown" ? `<span class="seg-lang">${e.language.toUpperCase()}</span>` : "";
      const srcBody = e.furigana_html || esc(e.text);
      const trBody =
        e.translation?.furigana_html || (e.translation?.text ? esc(e.translation.text) : "");
      const trans = e.translation?.text
        ? `<div class="speaker-seg-translation">${trBody}</div>`
        : '<div class="speaker-seg-translation" style="color:var(--text-muted);font-size:0.8rem">awaiting translation...</div>';
      const playBtn = mid
        ? `<button class="speaker-seg-play" data-idx="${i}" title="Play this segment">▶</button>`
        : "";
      return `<div class="speaker-segment" data-start="${e.start_ms}" data-end="${e.end_ms}" data-segment-id="${e.segment_id || ""}">
      <div class="speaker-seg-left">
        ${playBtn}
        <div>
          <div class="speaker-seg-time">${time} ${lang}</div>
          <div class="speaker-seg-text">${srcBody}</div>
        </div>
      </div>
      <div class="speaker-seg-right">${trans}</div>
    </div>`;
    })
    .join("");

  const playAllBtn =
    mid && totalSegs > 0
      ? `<button class="modal-btn" id="speaker-play-all" style="margin-left:auto">▶ Play All</button>`
      : "";

  const card = showModal(
    `
    <div class="speaker-modal-header">
      <div class="speaker-modal-dot" style="background:${speakerColor}"></div>
      <div class="speaker-modal-name" id="speaker-modal-current-name">${esc(speakerName)}</div>
      <button class="btn-ghost speaker-rename-btn" id="speaker-rename-btn" title="Rename speaker">Rename</button>
      <div class="speaker-modal-stats">
        <span>${totalSegs} segments</span>
        <span>${totalSec}s speaking</span>
        <span>${languages.join(", ") || "-"}</span>
        ${playAllBtn}
      </div>
      <button class="speaker-modal-close" id="speaker-modal-close-btn">&times;</button>
    </div>
    <div class="speaker-modal-body">${
      segHtml ||
      `
      <div class="speaker-modal-empty">
        <h4>No segments found for ${esc(speakerName)}</h4>
        <div>This usually means the meeting hasn't been finalized yet,
          or the speaker label in the timeline lane no longer matches
          any transcript entry. Try refreshing the meeting view.</div>
      </div>`
    }</div>
  `,
    "speaker-modal",
  );

  card.querySelector("#speaker-modal-close-btn")?.addEventListener("click", closeModal);

  const renameBtn = card.querySelector("#speaker-rename-btn");
  const nameEl = card.querySelector("#speaker-modal-current-name");
  renameBtn?.addEventListener("click", () => {
    const currentName = nameEl?.textContent?.trim() || speakerName;
    const inputHtml = `
      <input type="text" class="speaker-rename-input" id="speaker-rename-input" value="${esc(currentName)}" />
      <button class="btn-ghost" id="speaker-rename-save" style="color:var(--color-success);font-weight:600">Save</button>
      <button class="btn-ghost" id="speaker-rename-cancel" style="color:var(--color-text-muted)">Cancel</button>
      <div class="speaker-rename-row-error" id="speaker-rename-row-error" style="color:var(--color-recording);font-size:0.72rem;flex-basis:100%;min-height:1em"></div>
    `;
    nameEl.style.display = "none";
    renameBtn.style.display = "none";
    const container = document.createElement("div");
    container.className = "speaker-rename-row";
    container.innerHTML = inputHtml;
    nameEl.after(container);
    const input = container.querySelector("#speaker-rename-input");
    const saveBtn = container.querySelector("#speaker-rename-save");
    const cancelBtn = container.querySelector("#speaker-rename-cancel");
    const errEl = container.querySelector("#speaker-rename-row-error");
    input.focus();
    input.select();

    const closeRow = () => {
      container.remove();
      nameEl.style.display = "";
      renameBtn.style.display = "";
    };
    const setBusy = (busy) => {
      input.disabled = busy;
      saveBtn.disabled = busy;
      cancelBtn.disabled = busy;
      saveBtn.textContent = busy ? "Saving…" : "Save";
    };
    const showErr = (msg) => {
      errEl.textContent = msg || "";
    };

    const doRename = async () => {
      showErr("");
      const newName = input.value.trim();
      if (newName === currentName) {
        closeRow();
        return;
      }
      const validationErr = validateSpeakerName(newName);
      if (validationErr) {
        showErr(validationErr);
        input.focus();
        return;
      }

      // Collect every cluster_id this speaker maps to (typically 1,
      // can be 2-3 across diarize remaps). The Set drives one PUT
      // per cluster - server-side _propagate_rename coalesces them.
      const clusterIds = new Set();
      for (const s of segments) {
        const sp = (s.speakers || [])[0];
        if (sp && sp.cluster_id != null) clusterIds.add(sp.cluster_id);
      }
      if (store?.segments) {
        for (const [, ev] of store.segments) {
          if (ev.speakers?.length > 0) {
            const s = ev.speakers[0];
            if (s.identity === currentName || s.display_name === currentName) {
              if (s.cluster_id != null) clusterIds.add(s.cluster_id);
            }
          }
        }
      }
      if (clusterIds.size === 0) {
        showErr("No cluster ids found for this speaker - refresh and retry.");
        return;
      }

      // OPTIMISTIC mutations limited to surfaces the existing
      // onSpeakerRegistryChanged hook owns:
      // * registry
      // * store.segments speakers[].identity/display_name
      // The modal title and .speaker-timeline-lane-label DOM stay
      // on currentName until the network call succeeds, so there's
      // nothing to roll back on those if the fetch fails.
      for (const cid of clusterIds) renameSpeaker(cid, newName);
      if (store?.segments) {
        for (const [, ev] of store.segments) {
          const s = (ev.speakers || [])[0];
          if (s && (s.identity === currentName || s.display_name === currentName)) {
            s.identity = newName;
            s.display_name = newName;
          }
        }
      }
      _onChanged();

      if (!mid) {
        // No meeting id (e.g. live preview before save) - purely
        // client-side rename, deferred writes can apply immediately.
        nameEl.textContent = newName;
        document.querySelectorAll(".speaker-timeline-lane-label").forEach((el) => {
          if (el.textContent === currentName) el.textContent = newName;
        });
        closeRow();
        return;
      }

      setBusy(true);
      try {
        const results = await Promise.all(
          [...clusterIds].map((cid) =>
            fetch(_meetingsUrl(mid, `/clusters/${cid}/name`), {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ speaker_name: newName }),
            }),
          ),
        );
        const bad = results.find((r) => !r.ok);
        if (bad) {
          let detail = "";
          try {
            const body = await bad.json();
            detail = body?.error ? `: ${body.error}` : "";
          } catch {}
          throw new Error(`server ${bad.status}${detail}`);
        }
        // SUCCESS: now apply the deferred DOM writes.
        nameEl.textContent = newName;
        document.querySelectorAll(".speaker-timeline-lane-label").forEach((el) => {
          if (el.textContent === currentName) el.textContent = newName;
        });
        closeRow();
      } catch (e) {
        await _refreshFromServerAfterRenameFailure(mid, store);
        _onChanged();
        showErr(`Rename failed: ${e.message || e}. Try again.`);
        setBusy(false);
        input.focus();
        input.select();
      }
    };

    saveBtn.addEventListener("click", doRename);
    cancelBtn.addEventListener("click", closeRow);
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") doRename();
      if (e.key === "Escape") closeRow();
    });
  });

  if (mid) {
    card.querySelectorAll(".speaker-seg-play").forEach((btn) => {
      btn.addEventListener("click", () => {
        const seg = btn.closest(".speaker-segment");
        const startMs = parseInt(seg.dataset.start);
        const endMs = parseInt(seg.dataset.end);
        const segmentId = seg.dataset.segmentId || undefined;
        window.audioPlayer?.playSegment(
          mid,
          Math.max(0, startMs - SEEK_LEADIN_MS),
          endMs,
          segmentId,
        );
        card.querySelectorAll(".speaker-segment.playing").forEach((s) => s.classList.remove("playing"));
        seg.classList.add("playing");
      });
    });

    card.querySelector("#speaker-play-all")?.addEventListener("click", async () => {
      for (const seg of card.querySelectorAll(".speaker-segment")) {
        const startMs = parseInt(seg.dataset.start);
        const endMs = parseInt(seg.dataset.end);
        card.querySelectorAll(".speaker-segment.playing").forEach((s) => s.classList.remove("playing"));
        seg.classList.add("playing");
        seg.scrollIntoView({ behavior: "smooth", block: "center" });
        window.audioPlayer?.playSegment(mid, startMs, endMs);
        await new Promise((r) => {
          if (window.audioPlayer?.audio) window.audioPlayer.audio.onended = r;
          setTimeout(r, endMs - startMs + 1000);
        });
      }
    });
  }
}

/**
 * Open a modal to rename a speaker cluster from the detected-speakers
 * strip. POSTs to the cluster rename endpoint and updates the
 * client-side registry. `meetingId` falls back to
 * `window._gridRenderer?._meetingId` when omitted.
 *
 * hooks = { onSpeakerRegistryChanged }
 */
export function openSpeakerRenameModal(clusterId, currentName, color, hooks = {}) {
  const meetingId = hooks.meetingId ?? window._gridRenderer?._meetingId;
  const onChanged = hooks.onSpeakerRegistryChanged || (() => {});
  const store = hooks.store;
  const seqIndex = getSpeakerSeqIndex(clusterId);

  const card = showModal(`
    <div class="modal-card-header"><h2>Rename speaker</h2></div>
    <form id="rename-speaker-form" class="speaker-rename-modal-body">
      <div class="speaker-rename-modal-header-row">
        <div class="speaker-rename-modal-avatar" style="background:${color}">${seqIndex}</div>
        <div class="speaker-rename-modal-meta">
          <div class="speaker-rename-modal-current">Currently: ${esc(currentName)}</div>
          <div class="speaker-rename-modal-sub">Cluster ${esc(clusterId)}</div>
        </div>
        <div class="speaker-rename-modal-spacer"></div>
        <button type="button" class="btn-ghost speaker-sample-play" id="rename-sample-btn" aria-pressed="false" hidden>▶ Play sample</button>
        <audio id="rename-sample-audio" preload="none"></audio>
      </div>
      <label class="speaker-rename-modal-label" for="rename-speaker-input">New name</label>
      <input type="text" id="rename-speaker-input" class="speaker-rename-input" value="${esc(currentName)}" maxlength="64" autocomplete="off" />
      <div class="speaker-rename-modal-error" id="rename-speaker-error"></div>
      <div class="speaker-rename-modal-actions">
        <button type="button" class="btn-ghost" data-modal-close>Cancel</button>
        <button type="submit" class="btn-primary" id="rename-speaker-submit">Rename</button>
      </div>
    </form>
  `);

  const input = card.querySelector("#rename-speaker-input");
  const form = card.querySelector("#rename-speaker-form");
  const errEl = card.querySelector("#rename-speaker-error");
  const submitBtn = card.querySelector("#rename-speaker-submit");
  const playBtn = card.querySelector("#rename-sample-btn");
  const audio = card.querySelector("#rename-sample-audio");

  input?.focus();
  input?.select();

  // ── Audio playback: fetch sample_segment for this cluster ─────────
  // The endpoint already gives us per-cluster longest-block sampling
  // capped at 8 s; just point the <audio> at the matching byte range.
  if (meetingId && audio && playBtn) {
    (async () => {
      try {
        const r = await fetch(_meetingsUrl(meetingId, `/speakers`));
        if (!r.ok) return;
        const { speakers } = await r.json();
        const me = (speakers || []).find(
          (s) => Number(s.cluster_id ?? s.speaker_id) === Number(clusterId),
        );
        const sample = me?.sample_segment;
        if (sample && sample.start_ms != null && sample.end_ms != null) {
          audio.src = _meetingsUrl(
            meetingId,
            `/audio?start_ms=${sample.start_ms}&end_ms=${sample.end_ms}`,
          );
          playBtn.hidden = false;
        }
      } catch (e) {
        console.warn("rename modal: sample fetch failed", e);
      }
    })();

    const resetBtn = () => {
      playBtn.setAttribute("aria-pressed", "false");
      playBtn.textContent = "▶ Play sample";
    };
    playBtn.addEventListener("click", () => {
      if (audio.paused) {
        audio.play().then(
          () => {
            playBtn.setAttribute("aria-pressed", "true");
            playBtn.textContent = "⏸ Stop";
          },
          (err) => {
            console.warn("rename modal: audio play failed", err);
            resetBtn();
          },
        );
      } else {
        audio.pause();
        audio.currentTime = 0;
        resetBtn();
      }
    });
    audio.addEventListener("ended", resetBtn);
  }

  // Release the audio buffer when the modal closes. closeModal()
  // fires _onClose before tearing down the card, so this runs even
  // on Escape / backdrop click.
  card._onClose = () => {
    try {
      if (audio) {
        audio.pause();
        audio.removeAttribute("src");
        audio.load();
      }
    } catch {}
  };

  // ── Form submission lifecycle (validate → optimistic → fetch) ─────

  const setBusy = (busy) => {
    input.disabled = busy;
    submitBtn.disabled = busy;
    submitBtn.textContent = busy ? "Saving…" : "Rename";
  };
  const showErr = (msg) => {
    errEl.textContent = msg || "";
  };

  form?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    showErr("");
    const newName = input.value.trim();
    if (newName === currentName) {
      closeModal();
      return;
    }
    const validationErr = validateSpeakerName(newName, clusterId);
    if (validationErr) {
      showErr(validationErr);
      input.focus();
      return;
    }

    // OPTIMISTIC: registry only (the surfaces the hook covers).
    // Modal title (carried by the parent surface that called us)
    // and lane labels are repainted via onChanged, which routes
    // through the existing _refreshDetectedSpeakersStrip +
    // _refreshTranscriptSpeakerLabels helpers.
    renameSpeaker(clusterId, newName);
    onChanged();

    if (!meetingId) {
      closeModal();
      return;
    }

    setBusy(true);
    try {
      const resp = await fetch(
        _meetingsUrl(meetingId, `/clusters/${clusterId}/name`),
        {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ speaker_name: newName }),
        },
      );
      if (!resp.ok) {
        let detail = "";
        try {
          const body = await resp.json();
          detail = body?.error ? `: ${body.error}` : "";
        } catch {}
        throw new Error(`server ${resp.status}${detail}`);
      }
      closeModal();
    } catch (e) {
      // Roll back the optimistic registry update from canonical
      // server state, then surface the error inline. Modal stays
      // open so the operator can retry without losing their input.
      await _refreshFromServerAfterRenameFailure(meetingId, store);
      onChanged();
      showErr(`Rename failed: ${e.message || e}. Try again.`);
      setBusy(false);
      input.focus();
      input.select();
    }
  });
}

export function renderSpeakerTimeline(speakerLanes, durationMs, speakers, meetingId, hooks = {}) {
  const { store, onSpeakerRegistryChanged } = hooks;

  const container = document.getElementById("speaker-timeline");
  const lanesEl = document.getElementById("speaker-timeline-lanes");
  const timesEl = document.getElementById("speaker-timeline-times");
  const cursorEl = document.getElementById("speaker-timeline-cursor");

  if (!container || !lanesEl) return;

  container.style.display = "";
  lanesEl.innerHTML = "";
  timesEl.innerHTML = "";

  let zoomLevel = 1;
  const LABEL_WIDTH = 70;

  const sortedSpeakers = Object.entries(speakerLanes)
    .map(([id, blocks]) => {
      const serverName = speakers.find((s) => String(s.cluster_id) === id)?.display_name;
      const name = getSpeakerDisplayName(Number(id), serverName);
      return {
        id,
        blocks,
        totalMs: blocks.reduce((s, b) => s + (b.end_ms - b.start_ms), 0),
        name,
      };
    })
    .sort((a, b) => b.totalMs - a.totalMs);

  sortedSpeakers.forEach((speaker) => {
    const color = getSpeakerColor(speaker.id);
    const lane = document.createElement("div");
    lane.className = "speaker-timeline-lane";
    lane.dataset.clusterId = String(speaker.id);

    const label = document.createElement("div");
    label.className = "speaker-timeline-lane-label";
    label.textContent = speaker.name;
    label.style.color = color;
    label.style.cursor = "pointer";
    label.title = "Click to view speaker details";
    label.addEventListener("click", () => {
      showSpeakerModal(speaker.name, color, findSpeakerSegments(speaker.name, store), meetingId, {
        store,
        onSpeakerRegistryChanged,
      });
    });
    lane.appendChild(label);

    const track = document.createElement("div");
    track.className = "speaker-timeline-lane-track";

    for (const block of speaker.blocks) {
      const left = (block.start_ms / durationMs) * 100;
      const width = Math.max(0.15, ((block.end_ms - block.start_ms) / durationMs) * 100);
      const el = document.createElement("div");
      el.className = "speaker-timeline-block";
      el.style.left = `${left}%`;
      el.style.width = `${width}%`;
      el.style.background = color;
      el.dataset.segmentId = block.segment_id || "";
      el.dataset.startMs = String(block.start_ms);
      el.dataset.endMs = String(block.end_ms);
      el.title = `${speaker.name}: ${formatTime(block.start_ms)} - ${formatTime(block.end_ms)} - click to view transcript`;
      el.addEventListener("click", (e) => {
        e.stopPropagation();
        const seekStart = Math.max(0, block.start_ms - SEEK_LEADIN_MS);
        if (window.audioPlayer?._fullMeetingSrc) {
          window.audioPlayer.seekFullMeeting(seekStart, block.segment_id);
        } else {
          window.audioPlayer?.playSegment(meetingId, seekStart, block.end_ms, block.segment_id);
        }
        const row =
          document.querySelector(`.compact-block[data-segment-id="${block.segment_id}"]`) ||
          [...document.querySelectorAll("[data-segment-ids]")].find((e) =>
            e.dataset.segmentIds?.split(",").includes(block.segment_id),
          );
        if (row) {
          row.scrollIntoView({ behavior: "smooth", block: "center" });
          window.audioPlayer?._clearHighlight();
          row.classList.add("playing");
        }
      });
      track.appendChild(el);
    }

    track.addEventListener("click", (e) => {
      if (e.target === track) {
        const rect = track.getBoundingClientRect();
        const pct = (e.clientX - rect.left) / (rect.width * zoomLevel);
        const clickMs = Math.min(pct, 1) * durationMs;
        const candidates = speaker.blocks;
        if (candidates && candidates.length) {
          const nearest = candidates.reduce((best, b) =>
            Math.abs(b.start_ms - clickMs) < Math.abs(best.start_ms - clickMs) ? b : best,
          );
          const seekStart = Math.max(0, nearest.start_ms - SEEK_LEADIN_MS);
          if (window.audioPlayer?._fullMeetingSrc) {
            window.audioPlayer.seekFullMeeting(seekStart, nearest.segment_id);
          } else {
            window.audioPlayer?.playSegment(meetingId, seekStart, nearest.end_ms, nearest.segment_id);
          }
          const row =
            document.querySelector(`.compact-block[data-segment-id="${nearest.segment_id}"]`) ||
            [...document.querySelectorAll("[data-segment-ids]")].find((el) =>
              el.dataset.segmentIds?.split(",").includes(nearest.segment_id),
            );
          if (row) {
            row.scrollIntoView({ behavior: "smooth", block: "center" });
            window.audioPlayer?._clearHighlight();
            row.classList.add("playing");
          }
        } else if (window.audioPlayer?._fullMeetingSrc) {
          window.audioPlayer.seekFullMeeting(clickMs);
        }
      }
    });

    lane.appendChild(track);
    lanesEl.appendChild(lane);
  });

  const applyZoom = () => {
    lanesEl.querySelectorAll(".speaker-timeline-lane-track").forEach((track) => {
      track.style.transform = `scaleX(${zoomLevel})`;
      track.style.transformOrigin = "left";
    });
    updateTimeMarkers();
  };

  const updateTimeMarkers = () => {
    timesEl.innerHTML = "";
    const numMarkers = Math.max(4, Math.min(12, Math.round(6 * zoomLevel)));
    for (let i = 0; i <= numMarkers; i++) {
      const ms = (i / numMarkers) * durationMs;
      const span = document.createElement("span");
      span.textContent = formatTime(ms);
      timesEl.appendChild(span);
    }
    timesEl.style.transform = `scaleX(${zoomLevel})`;
    timesEl.style.transformOrigin = "left";
  };
  updateTimeMarkers();

  container.addEventListener(
    "wheel",
    (e) => {
      if (e.ctrlKey || e.metaKey) {
        e.preventDefault();
        const factor = e.deltaY < 0 ? 1.2 : 0.83;
        zoomLevel = Math.max(1, Math.min(20, zoomLevel * factor));
        applyZoom();
      }
    },
    { passive: false },
  );

  const updateCursor = () => {
    if (
      window.audioPlayer?.audio?.duration &&
      window.audioPlayer.audio.currentTime > 0
    ) {
      const pct = window.audioPlayer.audio.currentTime / window.audioPlayer.audio.duration;
      const trackEl = lanesEl.querySelector(".speaker-timeline-lane-track");
      const baseWidth = trackEl ? trackEl.offsetWidth / zoomLevel : 1;
      const cursorX = LABEL_WIDTH + pct * baseWidth * zoomLevel;
      cursorEl.style.left = `${cursorX}px`;
      cursorEl.style.display = "";

      if (zoomLevel > 1 && container.scrollWidth > container.clientWidth) {
        const viewLeft = container.scrollLeft;
        const viewRight = viewLeft + container.clientWidth;
        if (cursorX < viewLeft + 50 || cursorX > viewRight - 50) {
          container.scrollLeft = cursorX - container.clientWidth / 2;
        }
      }
    } else {
      cursorEl.style.display = "none";
    }
    requestAnimationFrame(updateCursor);
  };
  requestAnimationFrame(updateCursor);
}
