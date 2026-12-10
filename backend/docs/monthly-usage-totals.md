# Monthly usage totals

`hourly_usage` remains the source of usage and plan/shadow accounting. A small
`users/{uid}/monthly_usage_totals/{YYYY-MM}` document stores the five root usage
metrics, monthly sums and at most 31 daily subtotals. It contains no content or
credentials. Account erasure already enumerates the complete user subtree.

Every live usage write maintains these sums in the **same transaction** as
the hourly write. Sync once keys and partial-completion receipts govern both
writes; replay does not add a second charge. Ordinary live updates retain their
existing additive behavior. Maintenance adds one write per usage commit.
Ordinary/once/absolute/admin/migration writers also read the existing account
deletion marker, destructive gate and user root in that transaction, before any
receipt or source writes. Previously unfenced commits add three point reads
(once-key replays also check authority); rejected commits do not stamp receipts.
User-facing callers publish through `utils.analytics.record_usage`. If the
fence refuses publication, this helper lets the conversation/transcript/audio
pipeline complete while skipping the entire accounting transaction (including
the once receipt). `omi_fallback_total{component="usage_publication",
from_mode="publish",to_mode="skip",outcome="degraded"}` and its matching bounded log
separate `usage_root_missing` from `usage_fence_blocked`. No UID or content is
included. This includes roots absent before sync admission and roots removed
immediately before publication. Other database failures retain existing retry
semantics. Direct admin/migration writers still raise on refusal. Outside usage
publication, this PR adds no existing-root requirement to a user path: cold
reader rebuilds already return to the hourly query if the root is absent.

Existing projection sessions already read deletion/root/privacy authority in
their transaction, so their added monthly write reuses those checks. No
authority is cached across attempts. Maintenance remains on while the reader
is off. No entitlement or reservation
calculation changes, including Free; no authority checks are cached or removed.

Historical absolute overwrites, operator transcription resets, and historical
usage deletion invalidate `ready` in the same commit as their hourly mutation.
The next enabled read rebuilds from the existing year/month source query. This
transaction reads the monthly document before scanning and replaces its entire
baseline. Every concurrent writer touches that monthly document, so a cold seed,
reset, duplicate receipt, retry or backdated increment cannot silently lose or
double-apply a contribution. There is no periodic scan or background backfill.
An empty month is also a valid baseline. Because initialization materializes
derived user data, it takes the existing transactional `external_write_fence`
and requires an existing user root. Deletion/destructive-operation authorities
are read before the monthly counter and source query, so deletion cannot
inventory the subtree before the new counter lands. A blocked initialization
retains the old read path. Initialization adds five point reads to the old source
scan (outer total, transaction authorities/user/total); warm reads use one
document regardless of hour count.

Since-date reads retain the existing UTC **day** cutoff (even if the supplied
date includes hours/minutes). A prior-month cutoff includes the entire month;
a later-month cutoff returns zero. Seeding validates canonical stored IDs and
document names. Missing/mismatched/noncanonical legacy IDs, malformed counters,
or read/transaction failures use the original hourly query. No legacy rows are
omitted to populate a total. Current-hour and late/backdated source writes update
the same day and month atomically. Existing Redis caching and invalidation remain
independent of the durable total; Redis failure cannot turn a cache into authority.

## Reader rollout and rollback

`FIRESTORE_READ_LEVERS.usage_month_total` gates readers only. It originally
shipped at **0** because an old instance can write hourly usage without
maintaining totals. A mixed-writer rollout would undercount paid/Free allowance.
This accounting risk requires writer qualification before adding reader scope.

Current checked-in source declarations (2026-12-10; **not live attestation**):

| Reader surface | Cache / total percent | `FSR_USAGE_MONTH_TOTAL_EPOCH` |
| --- | --- | --- |
| Prod Cloud Run backend, backend-integration, backend-sync | 100 / 100 | `c2fs_20261026_r1` |
| Prod backend-projection-pump (derived from integration) | 100 / 100 | `c2fs_20261026_r1` |
| Prod Cloud Run backend-sync-backfill | 0 / 0 | `c2fs_20261026_r1` |
| Prod listen and pusher (readers off) | 0 / 0 | `c2fs_20261026_r1` |
| Base, jobs, desktop backend, dev services | 0 / 0 | `v1` (inactive) |

The configured monthly cache TTL remains 60 seconds. These source declarations
are not qualification of deployed writers or permission to change reader scope.
The old October rollout dates and 5% rehearsal are superseded; no scheduled
activation remains. See [the runtime train](../deploy/runtime_env/README.md)
for complete replacement-literal policy and the independent people ramp.

For this single-account selfhost, preserve the current source settings and
accounting safeguards. Cohorts hash UID **and lever name**: 5% selects stable
accounts independently per lever, not 5% of one account's requests or usage.
One account may still have many hourly rows and repeated reads; no actual
read savings or live settings are established here. Writers maintain totals
regardless of these reader gates; some verified allowance-baseline reads also
bypass them. Turning down either lever is not an accounting shutdown.

Any future scope change requires a separate reviewed proposal and lead admission:

1. Qualify **every** source writer: listen, pusher, backend, sync, backfill,
   integration, desktop Python helpers and operator/migration tooling. Verify
   actual serving artifacts and traffic, and drain old revisions/jobs before
   the soak. Never initialize cached totals against mixed-version writers.
2. Align qualified readers to a valid common production epoch while off before
   adding scope. Default `v1` is not approved. If old or unknown writers ran
   since initialization, keep affected readers off, requalify every writer and
   select a **new common epoch**; reusing potentially stale totals is unsafe.
3. Require **two hours** of artifact-bound synthetic/loopback equivalence with
   zero mismatches, no accounting/Free allowance, 5xx or live-p95 regression,
   and no contention errors; review origins and fallback rates. Preserve the
   coverage and independence floors below and obtain a separate lead ruling.
   No deadline or green source test authorizes a ramp.
4. Measure matched full-day workload windows and **D+1 billing**, including
   added writes, initialization, shadow reads and fallbacks in net economics.

Total-reader rollback (only through separately authorized config/release): set
`usage_month_total:0`, preserving every other lever. This restores hourly reads
for gated total callers and leaves maintenance on; cache and nongated verified
allowance-baseline reads are independent. It is not an accounting kill switch. If any old-writer code ran after a total
was initialized, keep readers off until all writers are upgraded **and change
the epoch before re-enabling**. A new epoch forces a transactional rebuild on
first use; simply toggling the lever back on is unsafe after an old-writer
rollback. Malformed/empty epoch values disable total reads.

## Offline qualification and retired rehearsal

`python backend/scripts/qualify_usage_month.py [--evidence receipt.json]` reports
`usage_month_cache` and `usage_month_total` qualification separately for backend,
backend-integration and backend-sync-backfill. Exit 1 means at least one blocker;
without evidence all six results are blocked. It reads local files only. A report
never changes configuration or authorizes activation: **lead2 must rule**.

The input is an operator attestation with links to the owning records. It must be
refreshed against actual serving artifacts/traffic; this checker validates the
declared gates, not the authenticity of external records. Do not treat local
unit tests or this PR as writer qualification or live health evidence.

JSON input fields (missing evidence fails closed):

- `common_epoch`: the qualified production epoch, never `v1`.
  `old_writers_since_initialization`: explicitly false only when established.
  If true or unknown, `previous_epoch` must name the old epoch and differ from
  the new common epoch. Requalify every writer and align readers at 0 before use.
  The retired packet preserves the existing epoch; it cannot perform this repair.
- `writers`: entries for `listen`, `pusher`, `backend`, `sync`, `backfill`,
  `integration`, `desktop`, `operator`, `migration`. Each names `artifact`, `ref`,
  `started_at`, `ended_at`, `valid_until` (timezone-aware ISO timestamps),
  `old_revisions_jobs_drained: true`, and the relevant contract:
  `maintains_totals: true` for total, `invalidates_cache: true` for cache. Writer
  qualification/drain observations must end before the soak begins.
- `services`: an entry for each target service plus the already-enabled
  `backend-sync` reader. Attest its serving identity, traffic and observation
  window, and confirm its epoch matches `common_epoch`; it needs no new-reader
  soak. Each service names `artifact`, `source_sha`
  (full Git SHA), `ref` (serving traffic receipt), `traffic_verified: true`, the
  same observation-window fields and `epoch`. Each target service also needs
  `cache_freshness_accepted: true` only after its admission scope accepts the
  existing 60-second TTL.
- Each target service's `soak` names that same `artifact`, `ref`, and observation-window
  fields covering at least two hours of synthetic/loopback equivalence, entirely
  within the verified serving-traffic window. Explicit
  integer zeros are required for `mismatches`, `accounting_regressions`,
  `free_allowance_regressions`, `http_5xx_regressions`, `live_p95_regressions`,
  `contention_errors`; `origins_reviewed` and `fallback_rate_reviewed` must be true.
- Each target service's `equivalence.cache` and `equivalence.total` names `source_sha`
  matching the serving source, `ref` to the test receipt, and `junit` (a path or
  list of paths relative to this JSON file). Use the existing suites below,
  from that source/artifact;
  the checker requires their existing equivalence test families and rejects
  reports containing skips, failures or errors. It adds no usage comparator.

Existing proof commands, run from the product root through the workspace's
`bin/omi-heavy run --` (JUnit artifacts are local, never committed):

```sh
backend/.venv/bin/python -m pytest backend/tests/unit/test_fsr_s4_caches.py --junitxml=/path/to/cache.xml
backend/.venv/bin/python -m pytest backend/tests/unit/test_monthly_usage_totals.py --junitxml=/path/to/total.xml
# Loopback Firestore emulator required; absent emulator must not count as PASS.
backend/.venv/bin/python -m pytest backend/tests/integration/test_monthly_usage_totals_firestore.py --junitxml=/path/to/transactional.xml
```

Use a separate pytest process for each file, per the backend test contract.
For `cache`, supply `"junit": "cache.xml"`; for `total`, supply
`"junit": ["total.xml", "transactional.xml"]`. The checker aggregates only their
existing results; it does not rerun usage arithmetic. This is source equivalence
evidence, separate from the service's two-hour soak receipt. Do not fabricate a
PASS report to fill an unavailable proof.

The obsolete 5% packet is retained byte-for-byte as
[historical evidence](../deploy/runtime_env/archive/usage-month-enable-5.patch),
with [retirement provenance](../deploy/runtime_env/archive/usage-month-enable-5.retirement.json).
It was introduced by upstream commit `99cdcf536b8253f3d65f333d9ac47157d1a51d54`
on 2026-11-07 and archived from source HEAD
`0298ad6e19a5d981f7c43fd017c329b1f17e17a4`. It is **retired**, outside composer
inputs, and **must not be applied**. There is no current pending activation packet.
Its historical proposal would restrict backend/integration from 100 to 5 and
add backfill readers from 0 to 5, leaving sync at 100/100; the derived projection
pump would follow integration. That is not a one-account request sampler.

Retirement changes no percentage, epoch, TTL, accounting code or qualifier.
The served-defaults fixture pins the entire current source lever maps, including
unrelated levers; refreshing that snapshot does not qualify live serving.
Any future rollout or rollback needs a new reviewed configuration/release with
current literal preimages and artifact-bound qualification, not this stale packet.
No savings are claimed by qualification or retirement.

## Attribution and expected economics

Existing billed-read counters carry constant origins:
`job:usage_month_total_read`, `job:usage_month_total_rebuild`, and
`job:usage_month_total_fallback`. Track them **together**, along with the original
monthly-stat callers; a moved caller is not a saving. Fallbacks also record
`omi_fallback_total{component="firestore_read",from_mode="monthly_total",
to_mode="hourly_query",reason="unavailable"}`.

The sprint report's latest-hour pool was 43.84M/day and its conditional target
was 40M/day. Those are a modeled budget, not measured savings from this change.
The separate funded `read_month` closed-bucket session and plan/shadow readers
remain on their existing paths; do not claim their disappearance. Replacement
cost is one small write per accounting commit, three authority reads per
previously unfenced commit attempt, a once-per-active-month seed, and another
seed after explicit correction/epoch changes. If W is the daily count of those
commit/replay attempts, subtract 3W from the modeled reader reduction, plus
seed scans, point reads and fallbacks; account separately for added writes.
Measure the original writer caller origins as well as all three reader origins.
For example, 1M such attempts/day adds 3M reads/day; the modeled 40M/day gross
reader reduction would then be at most 37M/day before seeds/fallbacks/retries.
Neither W nor the net saving is measured yet. Measure actual rates and
contention before considering shards or booking savings.

## Monthly usage shadow (SCA-4276 step 1)

Set `OMI_USAGE_MONTH_TOTAL_SHADOW_ENABLED=false` to stop these checks.
By default, `OMI_USAGE_MONTH_TOTAL_SHADOW_RATE=0.01` samples each eligible call.
The shadow uses the existing cache-shadow pool (two workers per process, no
queue). Each job issues one hourly query with the served cutoff, at the serving
Firestore read timestamp, with a five-second deadline and no retry. The limit
is 745 hourly documents so a complete 744-hour month can still qualify. A query
hitting the limit is incomplete. The shadow writes no Firestore data and its
result is used only for metrics.

`omi_usage_month_total_shadow_total` groups outcomes by `service`, `epoch` and
`path` (`total_uncached`, `cache_hit`, `free_allowance`). Free allowance covers
the verified monthly baseline used by reservations and chargeable-seconds
reads, plus baseline establishment. Reservations submit only the successful
transaction's snapshot, after commit. PTT charges and holds remain outside
this comparison.
The cache path compares the value in the Redis hit against its source snapshot.
The existing cache key, generation, TTL and returned value are preserved.
Cache entries with no projection timestamp (including hourly fallbacks and old
entries) count as skips. A cross-epoch cache hit or Firestore abort counts as a
race. The snapshot comparison measures equivalence at fill time, so the cache
invalidation and freshness checks in the artifact gate still apply.

`match` and `mismatch` are completed comparisons. A mismatch uses the largest
absolute difference among the five usage fields, with `delta_bucket` of
`le_1`, `le_60`, `le_3600` or `gt_3600`. Other outcomes use `none`. Treat
`race`, `skipped` (including saturated admission), `error`, and missing series
as no completed comparison. Source-read telemetry uses
`job:usage_month_total_shadow`. Include it and legacy `job:read_cache_shadow`
reads in the rollout's net read calculation.

For the later ramp gate, keep **100 completed comparisons per service, target
epoch and serving path** as a coverage floor in its artifact-bound qualification
window. Require `total_uncached` before expanding the total lever and
`cache_hit` before expanding the cache lever. Track `free_allowance` wherever
the verified baseline is used.

Before expanding a paid allowance read path, require **at least 299 independent
completed comparisons with zero mismatches** per service, target epoch and
qualifying path. This targets at least 95% probability of seeing one or more
mismatches at a 1% per-comparison mismatch rate (`1 - 0.99^299`). Repeated
observations of the same account and snapshot do not establish independence.
Use independently seeded synthetic/loopback cases to qualify paths with
insufficient independent live samples. Pair this check with the **two-hour
synthetic/loopback equivalence gate per artifact** and the existing latency,
accounting and contention gates.

The SCA-4276 attestation window ending 2026-11-24 20:20 UTC measured 24.33M
hourly reads/day across the listen and pusher since-date paths. At full
enrollment and the same workload, the expected hourly shadow cost for those
paths is about **243,300 reads/day** at 1% (about **12,165/day** at 5% reader
enrollment). Both levers were at 0 on those services in the attestation, so
that allowance caller pool contributes no projected/cache samples until a
separate ramp. Already-enabled Cloud Run and verified Free allowance paths add
their own shadow traffic. Per service, estimate it as the sample rate times
the eligible calls/day times the mean hourly source documents per call, with
a one-read floor for empty queries. The attestation did not measure that
eligible pool. Measure it separately before attributing aggregate cost.

The 24-hour GMP window ending 2026-11-25 02:24 UTC measured about 359,000
completed Free reservation decisions/day using
`omi_free_allowance_lease_decisions_total` filtered to the reasons returned by
`reserve()` (`reserved`, `allowance_exhausted`, `ledger_full`, `lease_expired`,
`already_settled`, `operation_too_old`). At 1%, this adds about 3,590 sampled
reservations/day before saturation and skips. Using the prior SCA-4276 GMP
cache-shadow mean of 57 reads/query as a proxy adds about **205,000 reads/day**,
bringing the prior already-serving estimate of about 200,000 to about
**405,000 incremental reads/day**. The proxy comes from cache-shadow traffic,
so measure the Free reservation query size during qualification. The separate
since-date listen and pusher caller pool contributes according to its own
enrollment.
