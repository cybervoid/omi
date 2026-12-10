# Self-host speaker-resolution cold-start headroom

The self-host backend derivative may opt into:

```dotenv
CONVERSATION_SPEAKER_COLD_START_TIMEOUT_SECONDS=120
CONVERSATION_SPEAKER_RESOLUTION_BUDGET_SECONDS=180
```

The cold allowance is for the first embedding attempt only. Later requests keep the
10-second cap. Every request is clamped to its caller's remaining budget; a shorter
advisory budget (including 5 seconds) always wins. A failed first cold attempt stops
this pass rather than issuing another inference request. Unset shared defaults stay
45 seconds for resolution and 10 seconds per embedding request. Enabled opt-in values
must be finite and positive; cold allowance must not exceed 120 seconds and the
opt-in resolver budget must not exceed 180 seconds.

HTTPX timeouts apply per IO phase, not as cancellable total wall-clock timers. Late
vectors are refused before cache/evidence publication. These settings do not promise
a cold-start latency SLO, completion of every clip, or correct final identities. They
do not add keepalives, warmup requests, minimum instances or provider deployment.

Source-read, version, manual/deletion and publication fences remain mandatory. A
source refusal blocks publication. The resolver emits
`event=conversation_speaker_source_refusal reason=<fixed-code>` for known internal
InventoryRefusal reasons; unknown or arbitrary exception arguments become `unknown`,
without logging arbitrary messages, object paths, audio, vectors or customer text.

Verification: `test_speaker_cold_start_budget.py`,
`test_speaker_source_refusal_logging.py`, and the existing speaker-source integration,
reader, custody, lifecycle and finalization suites. No real audio is needed for these
tests. A production replay requires its own authorization.

The November 25 derivative is based on immutable backend image `9519667b1878` and
changes only the resolver file plus the two image environment values. Broader future
source builds must carry this patch and the source-reader integration forward.
Rollback restores the previous image/compose; it cannot undo ordinary processing
writes made while either backend was running.

## Deployment verification

Use one approved image build over the exact running image, with an exclusive build
journal and persisted Docker output. If its client times out, do not blindly rebuild:
inspect that attempt's log, final tag and image ID. Legacy Docker may finish the
submitted build after the client has timed out. Deploy only after proving the exact
parent layers, the intended source hashes, the two allowed environment differences,
and a no-network compile/policy/redaction smoke check.

Before replacing the backend, verify it is idle, retain the previous image and private
compose backup, and archive terminal one-shot test receipts without archiving tokens.
Assert resolved Compose changes only the backend image; recreate only that service.
Then verify health, effective loaded policy, source hashes, other container IDs,
unchanged environment file, and bounded startup logs. Recover the persisted rollout
receipt on uncertainty rather than resubmitting the launch. A healthy rollout does
not authorize or prove a fresh media replay or correct speaker recognition.
