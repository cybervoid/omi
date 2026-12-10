"""Invocation-local source and revision fences for canonical publication."""

from functools import partial
from utils.conversations.speaker_source_context import SourceResolutionContext


def persist_with_fences(
    writer, uid, source_context, capture_group_refresh_fence, smart_merge_refresh, payload: dict
) -> bool:
    source_context.require_publish_allowed()
    source_kwargs = {} if source_context.fence is None else {"source_fence": source_context.fence}
    # A capture-group or smart-merge refresh may only land on the revision it reserved.
    if capture_group_refresh_fence is not None:
        group_id, group_revision, reservation_id = capture_group_refresh_fence
        return writer(
            uid,
            payload,
            expected_capture_group=(group_id, group_revision),
            capture_group_notes_refresh=(group_id, reservation_id),
            **source_kwargs,
        )
    if smart_merge_refresh is not None:
        return writer(uid, payload, smart_merge_refresh=smart_merge_refresh, **source_kwargs)
    return writer(uid, payload, **source_kwargs)


def bind_publication(writer, uid, capture_group_refresh_fence, smart_merge_refresh):
    context = SourceResolutionContext()
    return context, partial(persist_with_fences, writer, uid, context, capture_group_refresh_fence, smart_merge_refresh)
