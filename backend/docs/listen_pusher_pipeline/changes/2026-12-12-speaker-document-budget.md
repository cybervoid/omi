# Invocation-plan-sized speaker document allowance (offline candidate)

Structural preparation retains 256 document reads. The actual post-filtered
pending sequence sizes a once-only invocation allowance using spent B, owner plus
donor snapshots S <= 9, windows W <= 1500 and selected object incidences I:
max(256, B + S * (4W + 4I + 2)), capped at 16384. Zero work does not grow.
Metadata planning stops at 65536 object visits or ceiling saturation, validates
all remaining pending bindings, and conservatively clamps to the same ceiling.
No counters/deadlines are reset, shared limits mutated, reads cached or freshness
checks removed. Default direct make_reader callers retain 256; the production
resolver passes actual pending work. All other budgets and persistence fences
are unchanged; 90% coverage remains mandatory, not guaranteed by this change.

16384 is an explicit new candidate cost policy, 64x the old document ceiling,
not a read-efficiency improvement. Larger valid plans can still abstain. It can
permit more already-authorized embedding work; no production rollout authorized.
Fresh single-object cases: S7/W34 = 1925 including terminal checks;
S9/W34 = 2475; S7/W121 = 6797; S9/W121 = 8739.

Go port-map inspected: neither modified Python file nor the new helper is listed;
no Go change is required for this Python-only source inventory/reader path.
Verification: focused offline budget/integration/reader/adapter/preflight tests;
parent review and independent verification remain required before acceptance.
