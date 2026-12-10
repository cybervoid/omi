"""Refusal observability at the actual public resolver catch; synthetic inputs only."""

import logging

import pytest

from tests.unit.test_speaker_source_integration import synthetic  # noqa: F401
from utils.conversations import speaker_resolution as stage
from utils.conversations.speaker_source_context import SourceResolutionContext, SourceResolutionRefused
from utils.conversations.speaker_source_inventory import InventoryRefusal


@pytest.mark.parametrize(
    'reason, expected',
    [
        ('authority_changed', 'authority_changed'),
        ('deadline', 'deadline'),
        ('budget_documents', 'budget_documents'),
        ('adapter contains private customer text /bucket/path', 'unknown'),
    ],
)
def test_public_resolver_logs_only_fixed_reason_and_retains_refusal(synthetic, monkeypatch, caplog, reason, expected):
    f, calls = synthetic
    monkeypatch.setattr(stage, 'has_batch_authority', lambda *a: False)
    monkeypatch.setattr(stage, 'authoritative_for', lambda *a: False)
    monkeypatch.setattr(stage, 'resolution_enabled', lambda: True)
    monkeypatch.setattr(stage.conversations_db, 'get_manual_speaker_receipt', lambda *a: {})

    def refuse(*args, **kwargs):
        raise InventoryRefusal(reason)

    monkeypatch.setattr(stage, '_resolve', refuse)
    context = SourceResolutionContext(firestore_client=f.firestore)
    with caplog.at_level(logging.WARNING, logger=stage.__name__):
        stage.resolve_speakers_for_processing('owner', f.conversation, source_context=context)
    messages = [r.getMessage() for r in caplog.records]
    assert f'event=conversation_speaker_source_refusal reason={expected}' in messages
    assert not context.publish_allowed
    with pytest.raises(SourceResolutionRefused):
        context.require_publish_allowed()
    assert not calls and not f.storage.downloads
    assert '/bucket/path' not in caplog.text and 'private customer text' not in caplog.text


def test_unknown_exception_arguments_are_not_stringified():
    class Secret:
        def __str__(self):
            pytest.fail('refusal log must never stringify arbitrary objects')

    assert stage._source_refusal_reason(InventoryRefusal(Secret())) == 'unknown'
    assert stage._source_refusal_reason(InventoryRefusal('deadline', Secret())) == 'unknown'
    assert stage._source_refusal_reason(RuntimeError(Secret())) is None
