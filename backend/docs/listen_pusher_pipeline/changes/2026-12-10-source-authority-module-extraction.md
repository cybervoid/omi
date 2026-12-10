# Source authority module ownership (no behavior change)

Related contract: [Listen + Pusher pipeline](../../listen_pusher_pipeline.mdx).

Moved invocation-local publication, encoded-byte decoding, resolver audio acquisition,
notes policy and exceptional capture completion into cohesive leaves. Pure v3 matching
now lives in its policy module; streaming credential validation lives in pure config.

Canonical writer transaction read sets, source/deletion/owner/privacy/deadline guards,
completion dispatch ordering and source-derived versus legacy separation are unchanged.
The database notes leaf receives existing policy operations and adds no utils import.
Explicit immutable resolver operations are built at call time to retain patched bindings.
The shared lifecycle exception retains one identity. Registered orphan writer ownership
moves with its actual transaction body; assertions and publisher owners stay intact.

No wire, schema, provider/default/model, configuration, rollout or Go runtime change.
Mapped Go owners need no behavior port: this is Python ownership and call wiring only;
canonical persistence and completion semantics remain identical. Go gates are not waived.

Private verification evidence: source-size-refactor-implementation-report.md in the
upstream-sync-20261210 audit workspace. Native committed-source size remains a separate
parent gate; working-tree counts alone do not certify it.
