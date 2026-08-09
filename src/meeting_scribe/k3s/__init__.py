"""meeting-scribe k3s - single-node cluster lifecycle for the GB10 appliance.

This package owns the **public** k3s lifecycle so a blank or existing GB10 can
be stood up / upgraded entirely from the public repos, with no private monorepo
dependency. It is a faithful port of the monorepo ``sddc k3s`` helpers, adapted
to:

* raise ``click.ClickException`` instead of ``SddcError``;
* resolve the meeting-scribe repo via ``config.PROJECT_ROOT`` and the autosre
  repo via the operator's home (``~/autosre`` etc.) rather than a package walk;
* drop the ``sddc``-CLI shelling and the autoswe stack (out of public scope);
* install helm itself (``_ensure_helm``) so a fresh box needs nothing preinstalled.

The Click commands live in ``meeting_scribe.cli.k3s``; the helpers here are pure
Python and individually idempotent. See ``meeting_scribe.k3s._core``.
"""

from __future__ import annotations
