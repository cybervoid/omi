# Pinned upstream self-host integration candidate

Merge official upstream `2fa25410d1a720e3541191fe9f29322899396501` into
protected-fork base `d24c6550d1776d8c0edb01cd75613204de730b7d` on a disposable
sync branch, preserving stable ancestry and current upstream processing/recovery.
This source checkpoint is NOT a deployable release.

Additive conflict resolutions retain authenticated updater routes, self-host
signing-secret declarations and the post-settle Typesense synchronization hook.
Current upstream client providers/scopes and CI governance take precedence.
The local short-word floor override and its obsolete tests are retired in favor
of native short-listing/fragment/fanout semantics; runtime configuration is not
changed by this source merge. Search regression expectations include upstream's
new word-floor/tail diagnostic kwargs without weakening the settlement/order checks.

The deployed source-custody/publication-fence and V3 lease capabilities were added
after the stable base and must be reconciled/tested before any rollout. Do not
assume a conflict-free stable merge retains those capabilities. Keep source
identity/privacy/version checks, manual authority and cumulative budgets.

No service, recording, provider, scheduler, index, APK feed or runtime setting
changes are part of this checkpoint. Test fixtures allow acceptance runs, not
guard bypasses. Candidate build, integration/physical acceptance and immutable
rollout/rollback remain gates, with exact tested artifacts reused for promotion.
