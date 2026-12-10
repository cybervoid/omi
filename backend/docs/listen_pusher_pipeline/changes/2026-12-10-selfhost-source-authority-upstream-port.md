# Source custody compatibility on the pinned upstream integration candidate

Offline-only port of 5bf2c69ef9, a705c8e567 and the V3 summary lease fence from
3abe6603e6 onto the Dec 10 upstream merge. No rollout or flag activation.

- Keep server-only invocation receipts, exact owner/source/alias revisions and
  effective database identity. Revalidate every source in each canonical writer
  transaction, before writes, sharing the existing attempt/read/deadline bounds.
- Thread custody through the current processing generator, lifecycle facade,
  smart-merge/capture-group refresh and completed identity retry. Preserve native
  multipart transcript replacement, account-deletion marker checks, current
  manual assignments, privacy filtering, interrupted-notes and summary ownership.
- Source-derived clips use the exact source reader, never native legacy clip
  pacing/fallback, derived-ID cache or legacy evidence/final-pass publication.
  Legacy clips retain upstream paced embedding. Preserve full-window exact
  preflight before clipping, generation-pinned decode, opt-in cold budgets and
  once-only numeric readiness diagnostics (no extra reads or raised limits).
- Orphan recovery reads the separate summary lease even without parent V3
  markers. Native finalization owner, idle-open generation, deferred and terminal
  effects remain authoritative in addition to this check.

The four historical retained-inventory normalization commits are NOT replayed.
The follow-up current-path pre-discard proof now preserves old aliases/pieces
until full current manifest/held coverage and manual/deletion boundaries prove
replacement; see the retained-source pre-discard change note. Refusal retains
custody rather than granting obsolete storage access. It does not restore
historical records or guarantee every malformed transition can process.

Canonical completion now checks the account-deletion marker unconditionally in
the effective writer transaction. Native multipart input is bound by existing
manifest hash/codec validation plus parent/child SDK snapshot receipts, with
bounded child reads charged to the existing budgets and revalidated before
publication. Unknown pointers and exhausted budgets still refuse; no blanket
transcript support or runtime activation is claimed.

Optional capture-clock diagnostics and historical flag governance are excluded.
No new retry engine, provider calls, datastore/media mutation, runtime config or
deployment. Evidence: source-port-report.md and source-port-delta-ledger.md in the
operator's upstream-sync-20261210 audit directory. Parent owns full cross-cutting
preflight and promotion decisions; focused source tests are not release approval.
