# Vendored: inmo_go3

This is a vendored copy of the sddcinfo `inmo_go3` ch5 Bluetooth driver (our
own code, from `repos/INMO-go3`), pinned at source commit `d80e4be`.

`src/sovereignsight_hub` imports `inmo_go3` to drive the GO3 lens + GO-key over
the ch5 RFCOMM control channel. That repo is not on any package index and is not
installed in the meeting-scribe prod venv, so this copy is vendored in-tree to
travel with a normal `meeting-scribe` deploy instead of requiring a sibling
checkout.

Only the ch5 control path is vendored:

- `inmo_go3/__init__.py` (package version, `DEFAULT_MAC`, `CONTROL_CHANNEL`)
- `inmo_go3/core/` : `transport`, `messages`, `enums`, `framing`, `protobuf`,
  `_btworker` (spawned by `transport.py` as a subprocess under the system
  python, not imported), `enums_apps` and `messages_apps` (re-exported from the
  bottom of `enums.py` / `messages.py`, so both are load-bearing even though
  the hub does not import them by name)

`firmware_audit/`, `firmware_watch/`, `cli/`, and `spec/` are excluded: they are
unused by the hub (heavy, dev-tooling, or CLI-only).

No third-party dependency: none of the vendored modules import `opuslib` (that
is the A2DP/Opus audio path, which is not the ch5 lens path and is not vendored
here).

To refresh this copy, re-run the same file list from
`repos/INMO-go3/inmo_go3/` at a newer commit and update the pinned hash above.
