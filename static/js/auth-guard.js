// Universal early re-auth guard for authenticated app pages.
//
// meeting-scribe derives its admin/guest cookie from a per-boot HMAC subkey
// that ROTATES on every service restart (see scribe/features/status-poll.js).
// So after the server restarts, an existing browser session's cookie no longer
// verifies and the session must re-authenticate. The app's own status poll
// already redirects to /auth on that signal, but it does not cover every case:
//
//   * popout / PiP / float windows skip the status poll (POPOUT_MODE), and
//   * if the app's own bootstrap throws early, the poll never starts,
//
// either of which leaves the operator staring at a COMPLETELY EMPTY page while
// every API call 401s, with no path to re-auth.
//
// This guard runs independently of the app bootstrap, as the first script on
// the page. It probes /api/status once; on an auth failure it hard-redirects
// to /auth?next=... so re-auth is automatic, never a blank screen. It is loaded
// ONLY on authenticated pages: a public page (how-it-works, demo, ...) gets a
// legitimate 401 from /api/status and must NOT be bounced to sign-in.
(function () {
  "use strict";
  // Already on the sign-in form: nothing to guard (its own /api/admin/authorize
  // flow never 401s through here).
  if (location.pathname.indexOf("/auth") === 0) return;

  fetch("/api/status", { credentials: "same-origin" })
    .then(function (resp) {
      var redirectedToAuth =
        resp.redirected &&
        new URL(resp.url, location.origin).pathname.indexOf("/auth") === 0;
      if (resp.status !== 401 && resp.status !== 403 && !redirectedToAuth) return;

      // Output-only HDMI kiosk: its admin-only polls legitimately 403 on the
      // kiosk cookie, and it has no keyboard to sign in with, so it must stay
      // on its splash rather than navigate to /auth. body is parsed by the time
      // this async handler runs.
      if (document.body && document.body.dataset && document.body.dataset.role === "kiosk") return;

      // Drop the now-meaningless cookie so the reload after sign-in does not
      // re-send it, then send the operator to re-auth and back.
      try {
        document.cookie = "scribe_admin=; Max-Age=0; Path=/; SameSite=Strict; Secure";
      } catch (e) {
        /* non-fatal */
      }
      var next = encodeURIComponent(location.pathname + location.search + location.hash);
      location.replace("/auth?next=" + next);
    })
    .catch(function () {
      /* network blip: let the app's own retry/poll handle it */
    });
})();
