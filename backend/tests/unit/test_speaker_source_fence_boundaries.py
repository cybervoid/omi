"""Actual writer + SDK transactional wrappers, synthetic staged commit/retry only.

Unlike the shared ordering fixture, this local extension buffers all writes
until commit and injects one source conflict at commit. No datastore or provider IO.
"""

from copy import deepcopy
from datetime import datetime, timezone
import inspect
from types import SimpleNamespace

import pytest
from google.api_core.exceptions import Aborted
from google.api_core.datetime_helpers import DatetimeWithNanoseconds

from database import conversations, speaker_evidence, speaker_resolution_updates
from database.speaker_source_fence import (
    DocumentVersion,
    SpeakerSourceFenceRefused,
    freeze_receipt,
)
from tests.unit.fixtures.strict_firestore_transaction import (
    StrictFirestore,
    StrictFirestoreDocument,
    StrictFirestoreTransaction,
)

UID, CID, SOURCE = 'synthetic-fence-owner', 'synthetic-fence-conversation', 'synthetic-fence-source'
OWNER_PATH = ('users', UID, 'conversations', CID)
SOURCE_PATH = ('users', UID, 'conversations', SOURCE)
MARKER_PATH = ('account_deletions', UID)
AT = datetime(2026, 1, 1, tzinfo=timezone.utc)
MANUAL = {'speakers': {'2': {'person_id': 'manual-person', 'is_user': False, 'generation': 1}}}


class BufferedTransaction(StrictFirestoreTransaction):
    def __init__(self, database):
        super().__init__(database, require_begun=True)
        self._max_attempts = 3
        self.pending = []
        self.read_versions = {}

    def _clean_up(self):
        super()._clean_up()
        self.pending = []
        self.read_versions = {}
        self.has_written = False

    def _stage(self, operation, ref, data=None, **kwargs):
        self._assert_reference_belongs(ref)
        self.has_written = True
        self.pending.append((operation, ref, deepcopy(data), kwargs))

    def set(self, ref, data, *, merge=False):
        self._stage('set', ref, data, merge=merge)

    def update(self, ref, data):
        self._stage('update', ref, data)

    def create(self, ref, data):
        self._stage('create', ref, data)

    def delete(self, ref):
        self._stage('delete', ref)

    def _rollback(self):
        self.pending = []

    def _commit(self):
        store = self._database
        store.commit_attempts.append(deepcopy([(op, ref.path, data) for op, ref, data, _ in self.pending]))
        if store.marker_race:
            store.marker_race = False
            store.rows[MARKER_PATH] = {'wipe_status': 'pending_deletion'}
            store.revisions[MARKER_PATH] = AT
        if store.conflict_once:
            store.conflict_once = False
            store.revisions[store.conflict_path] = '2026-01-01T00:00:00.000000002Z'
        for path, revision in self.read_versions.items():
            if store.revisions.get(path) != revision:
                raise Aborted('synthetic concurrent source edit')
        for operation, ref, data, kwargs in self.pending:
            if operation == 'set' and kwargs.get('merge'):
                StrictFirestoreTransaction.update(self, ref, data)
            elif operation == 'delete':
                StrictFirestoreTransaction.delete(self, ref)
            else:
                getattr(StrictFirestoreTransaction, operation)(self, ref, data, **kwargs)
        store.commits += 1


class BufferedStore(StrictFirestore):
    project = 'synthetic-project'
    _database_string = 'projects/synthetic-project/databases/synthetic-database'

    def __init__(self, rows):
        super().__init__(rows, require_begun=True)
        self.revisions = {path: AT for path in self.rows}
        self.conflict_once = False
        self.conflict_path = SOURCE_PATH
        self.marker_race = False
        self.commit_attempts = []
        self.commits = 0

    def get_all(self, references, **kwargs):
        return [ref.get() for ref in references]

    def transaction(self, max_attempts=None):
        transaction = BufferedTransaction(self)
        self.transactions.append(transaction)
        return transaction


@pytest.fixture
def boundary(monkeypatch):
    original_get = StrictFirestoreDocument.get

    def read(ref, transaction=None, **kwargs):
        snapshot = original_get(ref, transaction=transaction, **kwargs)
        snapshot.reference = ref
        revision = ref._database.revisions.get(ref.path)
        snapshot.update_time = revision if snapshot.exists else None
        if transaction is not None:
            # Strings deliberately retain nanos in this fixture's commit checks too.
            transaction.read_versions[ref.path] = revision
        return snapshot

    monkeypatch.setattr(StrictFirestoreDocument, 'get', read)
    segments = [
        {
            'id': 'synthetic-segment',
            'speaker_id': 2,
            'person_id': 'manual-person',
            'is_user': False,
            'start': 0.0,
            'end': 10.0,
            'text': 'Synthetic speech.',
        }
    ]
    current = conversations._prepare_conversation_for_write(
        {
            'id': CID,
            'status': 'completed',
            'data_protection_level': 'standard',
            'transcript_segments': segments,
            'manual_speaker_assignments': MANUAL,
        },
        UID,
        'standard',
    )
    store = BufferedStore({OWNER_PATH: current, SOURCE_PATH: {'id': SOURCE, 'recording': True}})
    # These are deliberately strings: inherited datetime equality loses the nanos
    # that drive the synthetic commit conflict.
    store.revisions[SOURCE_PATH] = '2026-01-01T00:00:00.000000001Z'
    from database import transcript_multipart

    monkeypatch.setattr(transcript_multipart, 'get_data_plane_firestore_client', lambda: store)
    monkeypatch.setattr(conversations, 'db', store)
    monkeypatch.setattr(speaker_resolution_updates, 'get_firestore_client', lambda: store)
    monkeypatch.setattr(speaker_evidence, 'encrypt', lambda text, uid: text)
    for name in (
        '_sync_conversation_search_index',
        '_delete_conversation_search_index',
        'invalidate_people_stats_cache',
        'stop_quiet_check_for_conversation',
    ):
        monkeypatch.setattr(conversations, name, lambda *a, **kw: None)
    monkeypatch.setattr(conversations.terminal_settled, 'serving', lambda uid: False)
    monkeypatch.setattr(conversations.summary_delivery, 'emit_result', lambda *a, **kw: None)
    monkeypatch.setattr(conversations.pipeline_ledger, 'record_summary', lambda *a, **kw: None)
    from database import owner_identity_availability

    monkeypatch.setattr(owner_identity_availability, 'observe_safely', lambda *a, **kw: None)

    def make_fence(bound_store=None):
        return freeze_receipt(
            uid=UID,
            conversation_id=CID,
            versions=[DocumentVersion(CID, True, AT), DocumentVersion(SOURCE, True, '2026-01-01T00:00:00.000000001Z')],
            firestore_client=bound_store or store,
            transaction_timeout=2.0,
        )

    def write(kind, source_fence, payload_override=None):
        payload = {
            'id': CID,
            'status': 'completed',
            'data_protection_level': 'standard',
            'transcript_segments': [dict(segments[0], person_id='speculative-person', is_user=True)],
        }
        if payload_override is not None:
            payload.update(payload_override)
        if kind == 'normal':
            manifest = (
                payload.pop('transcript_segments') if isinstance(payload.get('transcript_segments'), dict) else None
            )
            prepared = conversations._prepare_conversation_for_write(payload, UID, 'standard')
            if manifest is not None:
                prepared['transcript_segments'] = manifest
            return inspect.unwrap(conversations.persist_processing_result_with_lifecycle)(
                UID, prepared, source_fence=source_fence
            )
        if kind == 'identity':
            return speaker_resolution_updates.persist_speaker_resolution_if_current(
                UID, payload, expected_updated_at=AT, source_fence=source_fence
            )
        return speaker_evidence.store_evidence(
            UID,
            CID,
            SimpleNamespace(model_dump_json=lambda: '{}'),
            expected_updated_at=AT,
            firestore_client=store,
            source_fence=source_fence,
        )

    return store, make_fence, write


@pytest.mark.parametrize('kind', ['normal', 'identity', 'evidence'])
def test_actual_writer_source_conflict_at_commit_replays_and_refuses(boundary, kind):
    store, make_fence, write = boundary
    before = deepcopy(store.rows)
    source_fence = make_fence()
    store.conflict_once = True
    with pytest.raises(SpeakerSourceFenceRefused, match='source_revision_changed'):
        write(kind, source_fence)
    assert store.rows == before
    assert store.commits == 0
    assert len(store.commit_attempts) == 1
    assert store.commit_attempts[0]  # Actual callback reached staged writes before conflict.
    assert source_fence._budget.attempts == 2  # Real SDK @transactional replay.


@pytest.mark.parametrize('kind', ['normal', 'identity', 'evidence'])
def test_actual_writer_refuses_other_database_before_reads_or_staging(boundary, kind):
    store, make_fence, write = boundary
    other = BufferedStore(deepcopy(store.rows))
    other._database_string = 'projects/synthetic-project/databases/unrelated'
    before = deepcopy(store.rows)
    with pytest.raises(SpeakerSourceFenceRefused, match='source_database_mismatch'):
        write(kind, make_fence(other))
    assert store.rows == before and not store.commit_attempts and store.commits == 0


@pytest.mark.parametrize('kind', ['normal', 'identity', 'evidence'])
def test_actual_writer_refuses_nanosecond_only_change(boundary, kind):
    store, make_fence, write = boundary
    source_fence = make_fence()
    store.revisions[SOURCE_PATH] = DatetimeWithNanoseconds.from_rfc3339('2026-01-01T00:00:00.000000002Z')
    before = deepcopy(store.rows)
    with pytest.raises(SpeakerSourceFenceRefused, match='source_revision_changed'):
        write(kind, source_fence)
    assert store.rows == before and store.commits == 0 and not store.commit_attempts


@pytest.mark.parametrize('kind', ['normal', 'identity', 'evidence'])
def test_actual_writer_matching_fence_preserves_current_manual_assignment(boundary, kind):
    store, make_fence, write = boundary
    before = deepcopy(store.rows[OWNER_PATH])
    write(kind, make_fence())
    assert store.commits == 1
    if kind == 'evidence':
        assert store.rows[OWNER_PATH] == before
        assert (*OWNER_PATH, 'speaker_evidence', 'current') in store.rows
    else:
        stored = store.rows[OWNER_PATH]
        segments = conversations.decode_transcript_segments_verified(
            UID, stored['transcript_segments'], bool(stored.get('transcript_segments_compressed'))
        )
        assert segments[0]['person_id'] == 'manual-person'
        assert segments[0]['is_user'] is False


def seed_native_multipart(store, *, changed=False):
    from database import transcript_multipart as mp, transcript_part_retirement as retirement

    segments = [
        {
            'id': f'synthetic-{i}',
            'start': i / 10,
            'end': (i + 1) / 10,
            'text': 'Synthetic speech.',
            'speaker_id': 2,
            'is_user': False,
        }
        for i in range(97)
    ]
    encoded = {'transcript_segments': b'x' * (mp.INLINE_TARGET + 1)}
    candidate = mp.prepare_write(UID, {'id': CID, 'transcript_segments': segments}, {}, encoded)
    manifest = candidate['manifest']
    store.rows[OWNER_PATH]['transcript_segments'] = manifest
    store.rows[OWNER_PATH][retirement.TRACKED_FIELD] = retirement.live_fingerprint(frozenset(manifest['parts']))
    for key, body in candidate['writes'].items():
        path = (*OWNER_PATH, mp.COLLECTION, key)
        store.rows[path] = {'blob': body}
        store.revisions[path] = AT
    if changed:
        segments[0]['text'] = 'Synthetic changed speech.'
        return {'transcript_segments': segments}
    return {'transcript_segments': manifest}


@pytest.mark.parametrize('representation', ['inline', 'multipart_unchanged', 'multipart_replaced'])
@pytest.mark.parametrize('status', ['pending_deletion', 'pending', 'wiping', None, 'cancelled', 'billing_failed'])
def test_canonical_marker_without_handback_preserves_policy(boundary, monkeypatch, representation, status):
    store, make_fence, write = boundary
    from database import transcript_multipart

    monkeypatch.setattr(conversations, 'current_handback', lambda: None)
    emitted = []
    monkeypatch.setattr(
        conversations.summary_delivery,
        'emit_result',
        lambda *a, **kw: emitted.append(kw) if kw.get('persisted', True) else None,
    )
    store.rows[MARKER_PATH] = {'wipe_status': status}
    store.revisions[MARKER_PATH] = AT
    from database import transcript_part_retirement

    monkeypatch.setattr(transcript_part_retirement, 'multipart_transcript_write_enabled', lambda uid: True)
    override = None
    if representation != 'inline':
        override = seed_native_multipart(store, changed=representation == 'multipart_replaced')
    blocked = status not in ('cancelled', 'billing_failed')
    if blocked:
        monkeypatch.setattr(
            conversations,
            '_plan_multipart_processing',
            lambda *a, **kw: pytest.fail('multipart planning before deletion refusal'),
        )
        before = deepcopy(store.rows)
        assert write('normal', make_fence(), override) is False
        assert store.rows == before
        assert not any(store.commit_attempts)
        assert emitted == []
    else:
        assert write('normal', make_fence(), override) is True


@pytest.mark.parametrize('representation', ['inline', 'multipart_unchanged', 'multipart_replaced'])
def test_canonical_marker_insert_at_commit_retries_and_declines_without_derived_publish(
    boundary, monkeypatch, representation
):
    store, make_fence, write = boundary
    emitted = []
    monkeypatch.setattr(
        conversations.summary_delivery,
        'emit_result',
        lambda *a, **kw: emitted.append(kw) if kw.get('persisted', True) else None,
    )
    from database import transcript_part_retirement

    monkeypatch.setattr(transcript_part_retirement, 'multipart_transcript_write_enabled', lambda uid: True)
    override = (
        seed_native_multipart(store, changed=representation == 'multipart_replaced')
        if representation != 'inline'
        else None
    )
    before = deepcopy(store.rows[OWNER_PATH])
    store.marker_race = True
    source_fence = make_fence()
    assert write('normal', source_fence, override) is False
    assert store.rows[OWNER_PATH] == before
    # An unchanged manifest first preloads outside the transaction, then CAS replays.
    assert source_fence._budget.attempts == (3 if representation == 'multipart_unchanged' else 2)
    assert store.commit_attempts[0] and not store.commit_attempts[1]
    assert emitted == []


def test_multipart_child_change_is_transactionally_fenced(boundary):
    from database.speaker_source_fence import TranscriptPartVersion
    from dataclasses import replace

    store, make_fence, write = boundary
    key = 'a' * 64
    path = (*OWNER_PATH, 'transcript_parts', key)
    store.rows[path] = {'blob': b'synthetic'}
    store.revisions[path] = AT
    source_fence = replace(make_fence(), transcript_parts=(TranscriptPartVersion(key, AT),))
    store.revisions[path] = '2026-01-01T00:00:00.000000001Z'
    before = deepcopy(store.rows)
    with pytest.raises(SpeakerSourceFenceRefused, match='transcript_part_changed'):
        write('normal', source_fence)
    assert store.rows == before and not store.commit_attempts


@pytest.mark.parametrize('kind', ['normal', 'identity', 'evidence'])
def test_multipart_child_race_at_commit_prevents_every_derived_writer(boundary, kind):
    from database.speaker_source_fence import TranscriptPartVersion
    from dataclasses import replace

    store, make_fence, write = boundary
    key = 'a' * 64
    path = (*OWNER_PATH, 'transcript_parts', key)
    store.rows[path] = {'blob': b'synthetic'}
    store.revisions[path] = AT
    source_fence = replace(make_fence(), transcript_parts=(TranscriptPartVersion(key, AT),))
    store.conflict_path = path
    store.conflict_once = True
    before = deepcopy(store.rows)
    with pytest.raises(SpeakerSourceFenceRefused, match='transcript_part_changed'):
        write(kind, source_fence)
    assert store.rows == before and store.commits == 0
    assert len(store.commit_attempts) == 1 and store.commit_attempts[0]
    assert source_fence._budget.attempts == 2
