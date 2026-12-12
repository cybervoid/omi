# Live fragment audio ownership

Live transaction planning preserves separate timed fragments when text normalization would erase capture windows or sync audio-source ownership. Cross-speaker word redistribution is refused for audio-evidenced fragments, including whole-text moves whose temporal extent previously stayed unchanged. Safe whole-fragment joins retain existing union rules; no word bounds are invented. Default/non-live combination stays compatible.

No wire, environment, flag default, tolerance, WAL/custody or historical record change. Transient proofs still expire on reload. This is an offline candidate, not activation or historical repair. Speaker coverage thresholds and sync authority remain unchanged; the separate sync overrun/overlap problems remain open.

Contract: [speaker assignments and audio pipeline](../../listen_pusher_pipeline.mdx). Evidence: focused native tests in `tests/unit/test_live_fragment_ownership.py`; external private implementation receipts in timing-fix-dec12.

## Review correction
The live dry-run also applies the canonical capture-clock duration/offset contract
to each input and to the actual emitted display extent [a.start, b.end]. The
existing 1.0-second tolerance is shared from a pure config module, not widened.
Received-union proofs do not bypass clock consistency. Invalid or incompatible
coordinates remain separate; no window is clamped or fabricated. Live policy
assertions now retain both owners; explicit default-combiner loss tests remain.
