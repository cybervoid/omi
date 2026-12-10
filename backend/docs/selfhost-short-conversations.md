# Self-host short conversation visibility

This upstream-sync candidate retires the local
`OMI_SELFHOST_KEEP_SHORT_CONVERSATIONS` word-floor override.
Use upstream's `CONVERSATIONS_V3_HOME_LIST_SHORT=on` to list eligible short
automatic conversations on Home. This is an explicit adoption of upstream
semantics, not identical behavior: short rows retain their below-minimum reason
and upstream fragment filtering and conversation-created eligibility rules.
Manual Finish, media/background classification and owner/privacy authority
remain upstream-controlled. Listing does not promise memory/task extraction.

The old variable no longer changes the candidate's visibility behavior.
Changing runtime environment or reprojecting existing rows is a rollout step,
not performed by merging source.

Conversation timing uses upstream's native controls:
`CONVERSATIONS_V3_SILENCE_GAP_SECONDS=120` and
`CONVERSATIONS_V3_LOCK_SECONDS=120` preserve the selected two-minute timings.
Cloud Tasks and model work add processing time afterward.

Roll back with the retained exact prior image/config snapshot; do not weaken
privacy or source-authority checks to recover a test recording.
