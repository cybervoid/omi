"""Source refusal must leave processing retryable before summaries or completion."""

from unittest.mock import Mock

import pytest

from tests.unit.test_empty_structure_minimum_fallback import (
    _empty_structure_conversation,
    pc,
)
from utils.conversations import lifecycle
from utils.conversations.processing_trigger import ProcessingTrigger
from utils.conversations.speaker_source_context import SourceResolutionContext, SourceResolutionRefused


def test_real_process_refusal_raises_before_summary_or_canonical_completion(pc, monkeypatch):
    from utils.conversations.v3 import service as v3_service

    # The finalizer invokes the processor under an existing V3 writer fence.
    monkeypatch.setattr(v3_service.fence, 'current', lambda: object())
    conversation = _empty_structure_conversation(v3_derived=True)
    summary = Mock(side_effect=AssertionError('summary reached after source refusal'))
    persist = Mock(side_effect=AssertionError('canonical completion reached after source refusal'))
    observed = Mock()
    effects = Mock()
    seen = []

    def refused_resolution(uid, current, *, source_context, **kwargs):
        assert current is conversation
        source_context.publish_allowed = False
        seen.append(source_context)
        return True  # Manual receipt success does not authorize source publication.

    monkeypatch.setattr(pc.funded_processing, 'enabled', lambda *a: False)
    monkeypatch.setattr(pc.historical_minimum, 'short_circuits', lambda *a: False)
    monkeypatch.setattr(pc, '_enrich_meeting_context', Mock(return_value=None))
    monkeypatch.setattr(pc, 'should_skip_omi_paid_postprocessing', lambda *a, **kw: False)
    monkeypatch.setattr(pc, 'resolve_speakers_for_processing', refused_resolution)
    monkeypatch.setattr(pc, '_get_structured', summary)
    monkeypatch.setattr(pc.lifecycle_service, 'persist_processed_conversation', persist)
    monkeypatch.setattr(pc.lifecycle_service, 'create_completed_conversation', persist)

    with pytest.raises(SourceResolutionRefused, match='^speaker_source_resolution_refused$'):
        pc.process_conversation(
            'synthetic-owner',
            'en',
            conversation,
            trigger=ProcessingTrigger.SERVER_RECOVERY,
            persistence_observer=observed,
            derived_effects_observer=effects,
        )

    assert len(seen) == 1
    summary.assert_not_called()
    persist.assert_not_called()
    observed.assert_not_called()  # In particular, never report lifecycle ownership=False.
    effects.assert_not_called()
    assert conversation.status == 'processing'


def test_source_refusal_exception_is_safe_and_allowed_context_is_noop():
    context = SourceResolutionContext()
    assert context.require_publish_allowed() is None
    context.publish_allowed = False
    with pytest.raises(SourceResolutionRefused) as error:
        context.require_publish_allowed()
    assert isinstance(error.value, RuntimeError)
    assert str(error.value) == 'speaker_source_resolution_refused'


@pytest.mark.parametrize(
    'extra',
    [
        {'smart_merge_refresh': (3, 'reservation')},
        {'expected_capture_group': ('group', 7), 'capture_group_notes_refresh': ('group', 'reservation')},
        {'interrupted_notes_fence': ('job', 2, 4)},
    ],
)
def test_lifecycle_preserves_native_fences_and_server_custody_together(monkeypatch, extra):
    sentinel = object()
    writer = Mock(return_value=True)
    monkeypatch.setattr(lifecycle.conversations_db, 'persist_processing_result_with_lifecycle', writer)
    monkeypatch.setattr(lifecycle, 'stamp_terminal_decision', lambda *a, **kw: None)
    assert lifecycle.persist_processed_conversation(
        'synthetic-owner',
        {'id': 'derived', 'status': 'completed'},
        source_fence=sentinel,
        **extra,
    )
    assert writer.call_args.kwargs['source_fence'] is sentinel
    for key, value in extra.items():
        assert writer.call_args.kwargs[key] == value
