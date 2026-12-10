# Source-derived speaker scenario fixture

Source-aware candidates must not borrow the legacy derived-ID final-pass stand-in as
source authority. The speaker scenario now writes the synthetic recording's actual
batch-lane PCM with native `upload_audio_chunks_batch`, then uses `audio_chunk_entry`
and `finalize_audio_file_group` to seed the original AudioFile before V3 builds aliases.
Generation, checksum, span and fingerprint values come from the local objects, not
fabricated successful authorization. The real source inventory, adapter, bounded
decoder, placement authorization, reader, owner/version/deletion checks and publication
fence still run. Batch WorkItems explicitly declare their real local `batch` timing
store, which the native projector stamps into provider metadata.

The storage peer remains a stand-in. Its lab-only adapters supply GCS-style listing
pages and stream-close metadata/create-only behavior missing from LocalBucket/LocalBlob.
It is not a cloud-storage concurrency certification. Native local generation checks
remain active. Standard-protection PCM is used; this does not exercise encrypted
staged artifacts. The legacy staged-unit stand-ins remain installed for older-head
experiments, and their invocation counters show whether they ran.

The owner/person Finish and partial-voices scenarios retain all voice thresholds and require
`resolution=resolved` plus `source_authority_min=1`, rather than incorrectly expecting
legacy `run_batch_final_pass=success`. The new report flag requires *all* of:
successful real source preparation, successful authorized decoded clip reads, a
successful real publication-fence validation, and zero legacy final-pass calls.
Observational wrappers return the original function's result unchanged and re-raise
failures unchanged. They never authorize publication. A metadata-only success cannot
satisfy the flag, and failed voice metrics remain failed.

Replay misses are blockers, not permission for vendor calls or model downloads.
Run with `--stt replay --speakers replay`, an owner-only external lab root, one job,
and a per-case deadline. The scenario CLI owns its emulator/Redis PIDs and cleanup.

## Placement provenance and retained refusals

Generic file-clock placement is not a store declaration. The source bridge now
uses native provider timing metadata and real source-inventory authorization to
select batch versus sync storage. Explicit sync source, conflicting provider
store declarations, unknown fingerprints/claims, deleted or revoked material,
manual-stop boundaries and true sample/interval overruns remain refusals. Exact
canonical origin-plus-relative placement avoids rounded-epoch endpoint errors;
it does not add an allowance outside the authorized interval.

The partial-voices scenario requires `resolution=resolved` and
`source_authority_min=1`, with its original attribution, owner/named accuracy,
wrong-name and voice-count limits unchanged. Its historical scenario ID is kept,
but a legacy final-pass outcome is no longer demanded on the source-derived path.
The report flag still refuses any recorded legacy pass, including a successful
one; do not disable legacy flags or forge successful source observations to pass.
