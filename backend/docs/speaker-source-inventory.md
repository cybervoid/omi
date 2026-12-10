# V3 speaker-source inventory

Status: deployed self-host overlay based on `d24c6550d1776d8c0edb01cd75613204de730b7d`,
with cold-start/refusal-observability updates in backend image `61acf1199560`.
Synthetic suites and bounded media diagnostics have run; end-to-end summary and
speaker identity acceptance remain incomplete. Metadata coverage does not prove
decoded alignment or speaker accuracy. Historical relabeling and replay are not
authorized by deployment or by this document.

## Serving boundary

`processing_speakers` carries an explicit `SourceResolutionContext` through the
resolver, process/lifecycle wrapper and canonical database writer. Completed
identity retry uses its own data-plane client and the same explicit context.
Receipts never enter the Conversation wire model, persisted dictionaries or GCS.
Partial V3 markers select refusal rather than derived-ID legacy reads.

Only existing per-window-cohort admissions can use the adapter. Existing placement,
text-window, unplaced, timing-store, manual receipt and owner thresholds remain.
`single_store_placements` consumes prepared source metadata in this path; it does
not create another legacy read session. Both inventory sites share one prepared
invocation. Legacy non-V3 paths retain their original readers/caches.

Derived rows do not use original-batch, sync-off or queued legacy final-pass
readers. V3 speaker evidence finalization/projection and durable embedding-cache
reads/writes are suppressed: the existing GCS overwrite cannot be atomically
fenced with Firestore authorization. Vectors and energies remain invocation-local.
Shadow grouping does not replace source-derived results with another evidence path.

## Metadata authority

`SpeakerSourceInventory` is a dependency-injected, SDK-free metadata core:

```python
inventory.prepare()
authority = inventory.authorize_window(segment_id, absolute_window, store='sync')
objects = inventory.chunks_for(authority)
namespace = inventory.cache_key(authority)
inventory.revalidate([authority], boundary='before-fetch')
```

Production SDK callbacks live in `speaker_source_adapter.prepare_sources`, which
returns the inventory, original Firestore snapshots, effective client and a bound
exact-generation fetch callback. Reads are scoped to authenticated
`users/{uid}/conversations/{id}` with explicit timeouts and no hidden retries.
Owner transcript clock/provenance inputs and audio aliases/pieces must match the
captured owner snapshot after processing admission. Manual receipt must also
match that snapshot. Sources are metadata-only reads; no source transcript is
hydrated. Transcript-lake pointers refuse rather than trigger unbudgeted hydration.
Opaque revisions retain Firestore nanoseconds; missing/locked/deleted rows refuse.

The canonical `playback_identity.resolve_sources` and `outline.playback_origin`
resolve each distinct original file and alias. Exact fingerprints, claims, pieces
and both owner/source deleted spans constrain allowed intervals. Only intervals
from the identical recording/file/store may union. Ambiguous, mixed, multi-file,
unstamped, raw/projection/receipt/frame routes refuse. Datetime parsing follows
outline UTC semantics. Metadata eligibility alone never authorizes voice evidence.

Objects retain authenticated UID, original recording/file, store, bucket, path,
positive generation and complete immutable original listing metadata. Primary
bucket omission is filled in the identity key only, not fingerprint input.
SDK pagination retains bucket collisions rather than path-only deduplication.
Whole original spans are retained, never narrowed to invent decoded coverage.

## Encoded reader and clips

`SpeakerSourceReader` shares the inventory budget plus cumulative download,
encoded-byte and decoded-byte limits. Its fetch callback pins bucket/path and both
requested generation and generation precondition. There is no raw fallback.
`decode_bounded` validates PCM lengths and Opus packet-count/length headers before
native output allocation; encrypted bytes are bound to the authenticated owner.
The generic playback decoder remains unchanged for other callers.

Metadata and decoded sample counts must agree. Full object identity, never bare
path, keys the local PCM cache. Cache hits refresh source authority too. Gaps,
overlap, contradictions, changed snapshots and reader failures revoke evidence.
Only inward-clipped complete samples wholly inside authorization reach the fake
or real embedding callback; no padding or gap filling is permitted. Long windows
use the existing middle-15-second policy. Timing store follows original effective
provider scope, saved sync provenance and final-batch timing stamps; a sole wrong
store is not a fallback. Duplicate segment IDs refuse before I/O.

Global PCM pool reservations cover full decoded objects and output clips and are
released after embedding. Before each new clip the adapter reserves document-read
headroom for its refreshes and final grouping/projection; exhaustion stops new
work without revoking already-valid evidence. Source-derived grouping and provider
timeouts are bounded by the resolver deadline. Revalidation occurs after provider
work and before any automatic output mutation, including scores. Failures mark
server custody unpublishable so a longer summary deadline cannot publish failed
source-derived output.

## Atomic publication

`database.speaker_source_fence.freeze_receipt` freezes exact owner/source versions
and effective Firestore database identity. Both canonical transactions validate it:

- `persist_processing_result_with_lifecycle` (normal processing, V3 builders and reprocessing);
- `persist_speaker_resolution_if_current` (completed identity retry).

Validation reads all frozen references **inside the writer transaction before
staging writes**. Commit conflicts retry against the original versions, not a
newly adopted authorization. Existence/revision changes, wrong UID/database/client,
invalid receipt and bounded replay/read/deadline exhaustion refuse publication.
Existing lifecycle, account-deletion, writer-lease, transcript/sync, capture-group,
smart-merge, privacy and current manual-assignment checks remain in place.
`store_evidence` also accepts a fence, although V3 auxiliary writes are suppressed.

Context custody is capped at 300 seconds including summary generation; its
transaction-only budget starts at the first guarded callback and is shared by
replays (10 seconds, at most five attempts and 128 document-read reservations).
Resolver metadata/download deadlines are stricter subdeadlines, not reset by
cache hits. The fence proves Firestore authorization freshness, not correctness
of a model's speaker match or object immutability across unpinned future reads.

## Limits and verification

Metadata caps: 256 aliases, 1500 pieces, 8 sources, 256 cumulative document reads,
8 documents per batch, 32 listing pages, 512 objects per page, 4096 inspected
objects and 1500 authorities. Invalid/skipped objects also consume inspection
budget. Media caps retain existing 600 per-window download attempts, 64 MiB
encoded bytes, 128 MiB decoded PCM and the shared 512 MiB process pool. Refusal
rather than partial inventory construction is deliberate. Large targets may only
produce partial evidence within these bounds; no all-target recovery is claimed.

Run the new discovered suites from `backend` in the existing Python 3.11 env:

```sh
python -m pytest tests/unit/test_speaker_source_{inventory,adapter,reader,decode,integration,fence}.py tests/unit/test_encoded_chunk_decode.py
```

Tests cover the real canonical resolver, synthetic SDK pagination and generation
reads, actual source-derived resolver integration, socket traps, sample clipping,
wrong-store refusal, missing authority, duplicate IDs, manual/source mutation,
cache refresh, shared pool release, retry/commit contention and preserved manual
assignments. Legacy speaker, evidence, placement, retry and lifecycle regressions
must accompany the focused suites. No real PCM/provider/datastore calls are used.

Standard `make preflight` is blocked in the deployed-baseline checkout because
`origin/main` is absent (`fatal: Not a valid object name origin/main`). This is not
a passing preflight. Formatting uses pinned Black 26.5.1. Final test counts and
command logs belong to the project handoff rather than this implementation guide.
