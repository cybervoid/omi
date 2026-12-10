"""Only deletion refuses a processor's write.

Lifecycle state does not: a discard is the system's own verdict that a
conversation held nothing, and a status records which generation ran. Fencing on
either stranded conversations a later sync had filled with speech — transcribed,
untitled, invisible to their owner, and beyond the in-app reprocess meant to
recover them, which hit the same fence — to prevent races never observed in
production.

Deletion is different in kind. It is a decision its owner made, and a merge
write to a missing document would create it.
"""

import os

import pytest

from tests.unit.fixtures.integration_contract_fakes import bind_marker
from unittest.mock import MagicMock

os.environ.setdefault(
    'ENCRYPTION_SECRET',
    'omi_ZwB2ZNqB2HHpMK6wStk7sTpavJiPTFg7gXUHnc4tFABPU6pZ2c2DKgehtfgi4RZv',
)

import database.conversations as conversations_db


class _Snapshot:
    def __init__(self, data):
        self.exists = data is not None
        self._data = data

    def to_dict(self):
        return self._data


class _Ref:
    def __init__(self, snapshot):
        self._snapshot = snapshot
        self.written = None

    def get(self, transaction=None):
        return self._snapshot

    def collection(self, _name):
        return self

    def document(self, _name):
        return self


class _Transaction:
    def set(self, ref, data, merge=False):
        self.marker_write_started = True
        ref.written = data

    def update(self, ref, data):
        self.marker_write_started = True
        ref.written = data


def _persist(monkeypatch, existing, *, smart_merge_refresh=None, marker=None):
    ref = _Ref(_Snapshot(existing))

    fake_db = MagicMock()
    fake_db.collection.return_value.document.return_value = ref
    fake_db.transaction.return_value = _Transaction()
    ref._client = fake_db
    ref.marker = bind_marker(monkeypatch, conversations_db, fake_db, 'uid-1', marker)

    monkeypatch.setattr(conversations_db, 'db', fake_db)
    monkeypatch.setattr(conversations_db.firestore, 'transactional', lambda fn: fn)

    persisted = conversations_db.persist_processing_result_with_lifecycle(
        'uid-1',
        {
            'id': 'conv-1',
            'status': 'completed',
            'discarded': False,
            'structured': {'title': 'Recovered'},
            # Present so the protection-level decorator skips its user lookup.
            'data_protection_level': 'standard',
        },
        smart_merge_refresh=smart_merge_refresh,
    )
    return persisted, ref


def test_smart_merge_refresh_write_requires_current_revision_and_lease(monkeypatch):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    state = {
        'revision': 2,
        'refreshed_revision': 1,
        'refresh_lease': {'owner': 'job', 'until': now + timedelta(minutes=1)},
    }
    assert _persist(monkeypatch, {'smart_merge': state}, smart_merge_refresh=(2, 'job'))[0] is True
    assert _persist(monkeypatch, {'smart_merge': state}, smart_merge_refresh=(1, 'job'))[0] is False
    assert _persist(monkeypatch, {'smart_merge': state}, smart_merge_refresh=(2, 'other'))[0] is False
    state['refresh_lease']['until'] = now - timedelta(seconds=1)
    assert _persist(monkeypatch, {'smart_merge': state}, smart_merge_refresh=(2, 'job'))[0] is False


def test_a_discarded_conversation_can_be_rewritten(monkeypatch):
    persisted, ref = _persist(monkeypatch, {'discarded': True, 'status': 'processing'})

    assert persisted is True
    assert ref.written is not None, 'a sync that filled it with speech must be able to land'
    assert ref.written['discarded'] is False, 'the write carries the fresh verdict, which is what unhides it'


def test_a_deleted_conversation_is_not_recreated(monkeypatch):
    persisted, ref = _persist(monkeypatch, None)

    assert persisted is False
    assert ref.written is None


def test_a_dead_lettered_conversation_can_be_rewritten(monkeypatch):
    # A finalization that exhausted its attempts leaves the conversation failed
    # and discarded. Fencing on either state made that terminal, so a later sync
    # carrying the speech it was missing could never revive it.
    persisted, ref = _persist(monkeypatch, {'discarded': True, 'status': 'failed'})

    assert persisted is True
    assert ref.written is not None


@pytest.mark.parametrize(
    'marker', [{}, {'wipe_status': None}, {'wipe_status': 'pending'}, {'wipe_status': 'pending_deletion'}]
)
def test_completion_refuses_present_or_malformed_marker_without_writes(monkeypatch, marker):
    persisted, ref = _persist(monkeypatch, {'status': 'processing'}, marker=marker)
    assert persisted is False
    assert ref.written is None
    assert len(ref.marker.reads) == 1


def test_completion_positive_marker_is_owner_plane_bound(monkeypatch):
    persisted, ref = _persist(monkeypatch, {'status': 'processing'})
    assert persisted is True
    assert len(ref.marker.reads) == 1
    with pytest.raises(AssertionError, match='owner mismatch'):
        ref.marker.resolve('another-owner', firestore_client=ref._client)
    with pytest.raises(AssertionError, match='plane mismatch'):
        ref.marker.resolve('uid-1', firestore_client=object())


def test_completion_cancelled_deletion_restores_access(monkeypatch):
    persisted, ref = _persist(monkeypatch, {'status': 'processing'}, marker={'wipe_status': 'cancelled'})
    assert persisted is True and ref.written is not None
