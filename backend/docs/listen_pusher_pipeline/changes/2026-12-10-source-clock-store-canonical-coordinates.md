# Source-authoritative clock/store and canonical coordinates

The legacy `locate` reason `sync` describes a proven file clock, not a mandatory
sync storage namespace. Existing native `final:batch` timing provenance selecting
`batch` now survives that clock label. Explicit sync scope/audio/store conflicts,
missing or invalid provenance, disabled stores, and source/owner/privacy fences
continue to refuse. No fallback reader, new source authority, or budget change.

In the existing proven upload-clock branch only, compose declared origin plus
relative endpoints exactly using rational decimal coordinates (or exact UTC
microseconds for datetime origins), then convert each endpoint once. This avoids
an epoch-sized float addition pushing an exact endpoint one ULP beyond the held
claim. Authorization is still strict: no epsilon, clamp, snap, sample rounding,
padding, alternate cut, or cap-derived repair. V2, capture, and untrusted clocks
retain their existing paths. Real ULP and full-sample overruns still refuse.

Contract context: [sync-off batch speaker evidence](../../listen_pusher_pipeline.mdx#sync-off-batch-speaker-evidence)
and [trusted capture-span placement](../../listen_pusher_pipeline.mdx#trusted-capture-span-placement-and-live-speaker-resolution).
No wire/payload/env/default/rollout flag changes; no activation or deployment.
The existing quiet-close wake `source=finalize` repair is already documented in
[completion integration contracts](2026-12-10-integration-contract-repairs.md)
and is not modified here.

Go parity review: neither `backend/utils/conversations/audio_placement.py` nor
`backend/utils/conversations/speaker_source_integration.py` is listed in
`backend-go/docs/port-map.yaml`; test/lab-only paths are excluded by its scope.
The inspected Go `internal/adapters/conversations/sync_speakers.go` performs
capture-only classification and preserves stored batch resolution; it does not
implement this Python source-inventory/PCM-window authorization bridge or its
origin-plus-relative file-clock composition. `speaker_scopes.go` handles scope
indexing and identity observations, not these source coordinates. No Go behavior
change is proposed for these two corrections; no Go files changed and full
`make check` is not asserted. Parent retains combined Go/release qualification.

Evidence: focused native integration receipts and exact patch/hash provenance
are recorded in `original-clock-placement-integration-report.md` in the private
integration evidence bundle. Earlier unchanged scenario verdicts remain red:
owner/person reads 275/200; partial reads 285/175 and legacy final-pass mismatch.
No scenario budget, quality threshold, or expectation has changed. Focused unit
verification is not a replay, broad preflight, or release-green approval.
