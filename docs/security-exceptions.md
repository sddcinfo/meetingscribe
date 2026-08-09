# Security exceptions

Accepted advisories with no clean upstream fix, recorded so the acceptance is a
reviewed decision, not a silent baseline entry. Each is also in
`.repo-audit/meetingscribe.security.baseline.json` (what keeps `sddc repo audit
security --gate` green); this file is the human rationale. Re-check every entry
at each public release, and drop it the moment a fixed version ships.

## torch CVE-2025-3000 (GHSA-rrmf-rvhw-rf47)

- **Package / version:** `torch==2.11.0` (`requirements.lock`), also the pinned
  CUDA wheel in `containers/{tts,pyannote}/Dockerfile`.
- **Advisory:** memory corruption reachable through `torch.jit.script`; local
  only, no remote vector.
- **Why accepted:** no fixed version is published (the advisory covers 2.6.0
  through current, including 2.11.0), and 2.11.0 is the wheel stack that passes
  the GB10 sm_121 benchmark, so downgrading is not an option either.
- **Runtime exposure:** we never call `torch.jit.script`, and torch only ever
  loads OUR own model weights from the operator-owned HF cache
  (`/data/huggingface`), never a model supplied over the network. The appliance
  is single-tenant and the attack is local-only, so there is no untrusted path
  into the vulnerable function.
- **Compensating controls:** single-tenant box, admin-cookie-gated UI, no
  arbitrary model upload, weights pinned by digest.
- **Owner:** sddc.info. **Review:** each public release (next: 2026-Q3).
- **Removal trigger:** PyTorch publishes a fixed version that resolves to
  2.11.0's stack, or the wheel stack moves past it. Then drop this entry and the
  baseline identity.

## esbuild GHSA-g7r4-m6w7-qqqr

- **Package / version:** `esbuild` (transitive, `wiki-site/package-lock.json`),
  pulled in by `astro@6.4.6` / vite.
- **Advisory:** the esbuild dev server (`esbuild serve`) sets a permissive CORS
  header, letting any site read dev-server responses. Severity low.
- **Why accepted:** it only affects the esbuild DEV server. `wiki-site` is the
  LLM documentation site, built statically with `astro build` and served as
  static files; the dev server is never run in production, and it does not ship
  in the appliance image at all. No clean fix is resolvable in the astro-pinned
  tree (`npm audit` reports no `fixed_version`), and bumping it would mean moving
  the whole astro/vite stack for a dev-only docs builder.
- **Runtime exposure:** none in the shipped appliance; dev-time only, on the
  maintainer's machine.
- **Owner:** sddc.info. **Review:** each public release.
- **Removal trigger:** an astro/vite release that pins a patched esbuild, or the
  wiki-site build tool changes. Then bump and drop this entry.
