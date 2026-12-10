# Retained current-upload custody proof

A completed current card can receive a later upload whose chunk-group file id changed.
The planner now proves redundancy before discarding the old pieces and aliases, rather
than interpreting any current file id as replacement coverage. The pure pre-discard
check requires exact stamped current metadata, explicit file clocks, same-recording
absolute held coverage, no deletion or chunk holes, and unchanged manual stop bounds.
On any unproven transition both old pieces and aliases remain; the strict source
reader may refuse processing. This is deliberately not permission to read stale ids,
a history repair, a retry queue, or an additional metadata/provider read.

Native planner grouping, manual Finish and overview rules remain unchanged. No flag,
budget, runtime configuration, or public payload changes. Targeted synthetic real-planner
coverage: `tests/unit/test_conversations_v3_retained_proof.py`; existing native-manual
planner regressions also run. Parent owns full preflight/lab and rollout acceptance.

Successful discard proofs now mark only the affected source recordings with the
existing invocation-local native `_v3_exact_capture_input` requirement (also used by
late-sync and receipt-copy decisions). Projection commit, SDK retry and between-batch
readback must refuse source revision changes rather than adopt newer manifests without
replanning. The requirement is not persisted, and unrelated plans retain native
speech-race tolerance. No database-fence expansion, additional reads or proof ledger.
Atomic synthetic planner-to-native-commit coverage:
`tests/unit/test_conversations_v3_retained_atomic.py`.
