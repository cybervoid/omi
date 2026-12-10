# Selfhost speaker-source preflight uses exact reader bounds

The source-backed speaker integration now uses the reader’s unchanged exact
`Decimal(str(start)) + samples / sample_rate` arithmetic as an additional check before admitting a
window. The original float coverage check remains mandatory too, because the
two interpretations can disagree in either direction. Float-rounded endpoints can compare equal while these bounds disagree.
Such a window now follows the existing per-window abstention path: it receives
no source authority, encoded fetch, decode or embedding. Independent, exactly
covered windows may proceed under the existing source/manual/version fence.

This is conservative acceptance narrowing in the selfhost source integration,
not an upstream cherry-pick, audio-gap repair or clock reconstruction. No
rounding, epsilon, padding, overlap selection or borrowed cache evidence is
introduced. Direct reader failures still revoke the invocation; identity
coverage thresholds and publication fences remain unchanged. Full requested
window coverage is still required before the existing 15-second clip trim.

No live flag, capture merge, transcript/wire payload or APK changes are included.
Upstream accepted-send-proof union is evaluated separately with offline flag
matrices; the retired preservation branch must not be reactivated. Genuine
unknown/partial redistribution cases remain abstentions.
