"""Pre-write notes policy; receives policy operations from the canonical writer.

No database-to-utils imports or transaction ownership cross this leaf.
"""

from typing import Any, Mapping
from dataclasses import dataclass
from models.structured import Structured


@dataclass(frozen=True)
class NotesPolicy:
    datetime: Any
    timezone: Any
    effective_user_title: Any
    title_for_stability: Any
    valid_title: Any
    notes_pending: Any
    clean_structured: Any
    content_units: Any
    stable_title: Any
    title_basis: Any
    stamp_home_display: Any
    output_fingerprint: Any
    parse_payload_strict: Any
    v3_metrics: Any
    NOTES_OUTPUT_HASH: Any
    PENDING_TITLE_STAND_IN: Any


def _quality_processing_notes(uid: str, data: dict, existing: Mapping[str, Any], *, policy) -> None:
    generated = data.get('structured')
    if not isinstance(generated, dict) or data.get('discarded'):
        return
    user_title = policy.effective_user_title(existing.get('user_title'))
    prior = policy.title_for_stability(existing)
    if user_title is None and not policy.valid_title(prior) and policy.notes_pending(generated):
        # A capture stub or raw completion has no notes to title. A fallback
        # title here would present the row as finished and keep the batch
        # projection from registering its first-summary obligation. A stored
        # stand-in (server minimum) stays; a stored placeholder is cleared.
        stored = existing.get('structured')
        stored_title = stored.get('title') if isinstance(stored, Mapping) else None
        # Same sanitization as generated notes (unsafe narration, quality flags). A
        # usable stand-in title keeps the policy from recording a title fallback
        # for a row that never had notes; the real title is set just below.
        cleaned = policy.clean_structured({**generated, 'title': policy.PENDING_TITLE_STAND_IN})
        cleaned['title'] = stored_title if policy.valid_title(stored_title) else ''
    elif user_title is not None:
        cleaned = policy.clean_structured(generated)
        cleaned['title'] = user_title
    else:
        cleaned = policy.clean_structured(generated)
        units = data.get('content_word_units')
        if units is None:
            units = policy.content_units(data.get('transcript_segments', []))
        cleaned['title'], reason = policy.stable_title(
            prior,
            cleaned['title'],
            previous_units=existing.get('title_content_units') or 0,
            current_units=units,
        )
        if units or existing.get('title_content_units'):
            data['title_content_units'] = policy.title_basis(existing.get('title_content_units'), units, reason)
        if reason:
            data['title_change_reason'] = reason
            data['title_changed_at'] = policy.datetime.now(policy.timezone.utc)
    if existing.get('user_overview'):
        cleaned['overview'] = existing['user_overview']
    data['structured'] = cleaned
    # Every account: when a derived row first got a valid title, set once by the write that brings it.
    data.update(policy.v3_metrics.first_title_stamp(existing, data, policy.datetime.now(policy.timezone.utc)))
    if data.get(policy.NOTES_OUTPUT_HASH):
        document_path = '/'.join(('users', uid, 'conversations', str(data['id'])))
        parsed = policy.parse_payload_strict(Structured, cleaned, document_path=document_path)
        data[policy.NOTES_OUTPUT_HASH] = policy.output_fingerprint(parsed)
    data.update(policy.stamp_home_display(uid, {**existing, **data}, 'conversation'))
