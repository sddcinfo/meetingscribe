// System-status card for the :4443 net-daemon admin shell.
//
// The net daemon (:4443) is a SEPARATE process from the main
// meeting-scribe service (:443). This card polls the same-origin
// aggregator GET /api/admin/system/status (which probes :443
// server-side, forwarding the admin cookie) so the operator can see
// whether meeting-scribe itself + its backends are up - with no
// cross-origin fetch and no hardcoded AP IP (works over AP or wired
// LAN). Mirrors the WAN/provision card pattern: data-state pills, ~30s
// poll, and the shared 401/403 -> /auth recovery.

(function () {
  "use strict";

  var POLL_MS = 30000;
  var topPill = document.getElementById("nd-main-status");
  var card = document.getElementById("system-card");
  var headline = card && card.querySelector(".system-headline");
  var mainPill = card && card.querySelector(".system-pill-main");
  var backendsList = card && card.querySelector(".system-backends");
  var warpBanner = card && card.querySelector(".system-warp-banner");

  // Nothing to drive (e.g. markup absent) - bail quietly.
  if (!topPill && !card) return;

  function setPill(el, text, state) {
    if (!el) return;
    el.textContent = text;
    if (state != null) el.dataset.state = state;
  }

  function backendState(b) {
    if (!b || typeof b !== "object") return { state: "off", label: "unknown" };
    var status = b.status || (b.ready ? "active" : "down");
    if (b.ready || status === "active") return { state: "ok", label: "ready" };
    if (status === "loading") {
      return { state: "loading", label: b.detail ? "loading - " + b.detail : "loading" };
    }
    return { state: "err", label: b.detail ? status + " - " + b.detail : status };
  }

  function renderBackends(backends) {
    if (!backendsList) return;
    backendsList.textContent = "";
    var names = Object.keys(backends || {});
    if (!names.length) return;
    names.sort();
    names.forEach(function (name) {
      var bs = backendState(backends[name]);
      var li = document.createElement("li");
      li.className = "system-backend-row";
      var label = document.createElement("span");
      label.className = "system-backend-name";
      label.textContent = name;
      var pill = document.createElement("span");
      pill.className = "nd-status-pill system-backend-pill";
      pill.dataset.state = bs.state;
      pill.textContent = bs.label;
      li.appendChild(label);
      li.appendChild(pill);
      backendsList.appendChild(li);
    });
  }

  function render(data) {
    var main = data.main;
    var topText, topState, headText;
    if (main === "reachable") {
      topText = "Main app ready";
      topState = "ok";
      var meeting = data.meeting;
      headText =
        meeting && meeting.state === "recording"
          ? "Recording in progress"
          : "Ready - idle";
    } else if (main === "auth_required") {
      topText = "Main app: sign in";
      topState = "warn";
      headText = "Sign-in required to read main-app status";
    } else if (main === "down") {
      topText = "Main app down";
      topState = "err";
      headText = "Main service not responding";
    } else {
      topText = "Main app warming up";
      topState = "warn";
      headText = "Main service warming up (k3s / model load)";
    }
    setPill(topPill, topText, topState);
    setPill(mainPill, topText, topState);
    if (headline) headline.textContent = headText;

    renderBackends(data.backends);

    if (warpBanner) {
      if (data.warp_degraded) warpBanner.removeAttribute("hidden");
      else warpBanner.setAttribute("hidden", "");
    }
  }

  function poll() {
    fetch("/api/admin/system/status", { credentials: "same-origin" })
      .then(function (r) {
        // The output-only HDMI kiosk (data-role="kiosk", no keyboard) must
        // never leave the popout for /auth, so suppress the bounce there.
        if ((r.status === 401 || r.status === 403) && location.pathname !== "/auth"
            && document.body.dataset.role !== "kiosk") {
          location.replace("/auth");
          return null;
        }
        if (!r.ok) return null;
        return r.json();
      })
      .then(function (data) {
        if (data) render(data);
        else {
          setPill(topPill, "Status unavailable", "warn");
          setPill(mainPill, "Status unavailable", "warn");
        }
      })
      .catch(function () {
        setPill(topPill, "Status unavailable", "warn");
        setPill(mainPill, "Status unavailable", "warn");
      });
  }

  poll();
  setInterval(poll, POLL_MS);
})();
