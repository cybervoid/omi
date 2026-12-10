"""Orphan mutations honor V3 ownership without touching source-authority rows."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from database import conversation_processing_recovery as recovery
from tests.unit.fixtures.strict_firestore_transaction import StrictFirestore, StrictFirestoreDocument

NOW = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
ADMITTED = NOW - timedelta(hours=1)
PATHS = ['stamp', 'unstampable', 'complete']


@pytest.fixture
def world(monkeypatch):
    db = StrictFirestore()
    user = db.collection('users').document('lease-user')
    conv = user.collection('conversations').document('orphan')
    lease = user.collection('conversation_v3_leases').document('summary-orphan')
    reads = []
    original_get = StrictFirestoreDocument.get

    def get(ref, transaction=None, **kwargs):
        snapshot = original_get(ref, transaction=transaction, **kwargs)
        if transaction is not None:
            reads.append((ref.path, transaction))
        snapshot.update_time = ADMITTED
        return snapshot

    monkeypatch.setattr(StrictFirestoreDocument, 'get', get)
    return db, conv, lease, reads


def invoke(world, path, patch=None):
    db, conv, _lease, _reads = world
    data = {'status': 'processing', 'structured': {'title': 'Existing title', 'overview': ''}}
    if path == 'complete':
        data['processing_admitted_at'] = ADMITTED
    data.update(patch or {})
    db.rows[conv.path] = data
    tx = db.transaction()
    jobs = lambda job_id: db.collection('conversation_finalization_jobs').document(job_id)
    if path == 'stamp':
        result = recovery._stamp_processing_admission_if_absent_txn(tx, conv, NOW, jobs)
    elif path == 'unstampable':
        result = recovery._complete_unstampable_orphan_conversation_txn(
            tx, conv, NOW - timedelta(minutes=15), jobs, now=NOW
        )
    else:
        result = recovery._complete_orphan_conversation_txn(tx, conv, ADMITTED, NOW, job_ref_for_id=jobs)
    return result, tx, deepcopy(data)


@pytest.mark.parametrize('path', PATHS)
@pytest.mark.parametrize('marked_v3', [False, True])
def test_live_owner_blocks_every_parent_mutation(world, path, marked_v3):
    db, conv, lease, reads = world
    db.rows[lease.path] = {'token': 'synthetic-owner', 'until': NOW + timedelta(minutes=4)}
    result, tx, before = invoke(world, path, {'recording': {'version': 3}} if marked_v3 else {})
    assert not result
    assert not tx.updates and not tx.sets and not tx.deletes
    assert db.rows[conv.path] == before
    assert reads == [(conv.path, tx), (lease.path, tx)]


@pytest.mark.parametrize('path', PATHS)
@pytest.mark.parametrize('lease_state', ['absent', 'expired', 'boundary', 'released'])
def test_crashed_or_missing_owner_allows_normal_recovery(world, path, lease_state):
    db, conv, lease, reads = world
    if lease_state != 'absent':
        db.rows[lease.path] = {
            'token': None if lease_state == 'released' else 'synthetic-owner',
            'until': NOW + timedelta(minutes=4) if lease_state == 'released' else NOW,
        }
        if lease_state == 'expired':
            db.rows[lease.path]['until'] -= timedelta(seconds=1)
    result, tx, before = invoke(world, path)
    assert result
    assert (lease.path, tx) in reads  # absent leases must also be in the transaction read set
    assert len(tx.updates) == 1
    assert tx.updates[0][0] == conv.path
    if path == 'stamp':
        assert tx.updates[0][1] == {'processing_admitted_at': NOW}
    else:
        assert db.rows[conv.path]['status'] == 'completed'
        assert db.rows[conv.path]['relevance_decision']['trigger'] == (
            'oversized_terminal' if path == 'unstampable' else 'orphan_terminal'
        )
        assert db.rows[conv.path].get('processing_admitted_at') == before.get('processing_admitted_at')


@pytest.mark.parametrize('path', PATHS)
@pytest.mark.parametrize('job_status', ['queued', 'leased', 'blocked_byok', 'completed', 'dead_letter'])
def test_durable_job_fence_is_preserved(world, path, job_status):
    db, conv, _lease, _reads = world
    job = db.collection('conversation_finalization_jobs').document('job')
    db.rows[job.path] = {'status': job_status}
    result, tx, _ = invoke(world, path, {'finalization_job_id': 'job'})
    assert result == (job_status in recovery.jobs.TERMINAL_JOB_STATUSES)
    assert bool(tx.updates) == result


@pytest.mark.parametrize('path', PATHS)
@pytest.mark.parametrize(
    'patch',
    [
        {'deleted': True},
        {'discarded': True},
        {'deferred': True},
        {'status': 'completed'},
        {'finalization_engine': 'go', 'finalization_owner_epoch': 1},
    ],
)
def test_other_ownership_and_lifecycle_guards_remain_closed(world, path, patch):
    db, conv, _lease, _reads = world
    result, tx, before = invoke(world, path, patch)
    assert not result and not tx.updates
    assert db.rows[conv.path] == before


def test_scanned_generation_must_still_match_without_lease(world):
    result, tx, _ = invoke(world, 'complete', {'processing_admitted_at': NOW})
    assert not result and not tx.updates


@pytest.mark.parametrize('path', PATHS)
def test_lease_read_failure_propagates_without_writing(world, monkeypatch, path):
    db, conv, lease, _reads = world
    original_get = StrictFirestoreDocument.get

    def get(ref, **kwargs):
        if ref.path == lease.path:
            raise RuntimeError('synthetic lease read unavailable')
        return original_get(ref, **kwargs)

    monkeypatch.setattr(StrictFirestoreDocument, 'get', get)
    with pytest.raises(RuntimeError, match='synthetic lease read unavailable'):
        invoke(world, path)
    assert not db.transactions[-1].updates
    assert db.rows[conv.path]['status'] == 'processing'


@pytest.mark.parametrize('path', PATHS)
@pytest.mark.parametrize('initial_lease', ['absent', 'expired'])
def test_simulated_commit_conflict_rereads_concurrent_acquire_or_renew(monkeypatch, path, initial_lease):
    """Inject commit Aborted; real SDK retry plumbing, simulated datastore only.

    This is not emulator contention proof. The strict fixture intentionally does
    not model retries/rollback, so use SDK write staging and mocked transport
    seams instead of teaching a permissive fake transaction semantics.
    """
    from types import SimpleNamespace

    from google.api_core.exceptions import Aborted
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import firestore
    from google.cloud.firestore_v1.document import DocumentReference

    client = firestore.Client(project='demo-orphan-lease', credentials=AnonymousCredentials())
    user = client.collection('users').document('synthetic-user')
    conv = user.collection('conversations').document('orphan')
    lease = user.collection('conversation_v3_leases').document('summary-orphan')
    before = {'status': 'processing', 'structured': {'title': 'Synthetic', 'overview': ''}}
    if path == 'complete':
        before['processing_admitted_at'] = ADMITTED
    lease_row = {} if initial_lease == 'absent' else {'token': 'old-owner', 'until': ADMITTED}
    reads, commits, begins = [], [], []
    tx = client.transaction(max_attempts=3)

    def begin(retry_id=None):
        begins.append(retry_id)
        tx._id = f'synthetic-attempt-{len(begins)}'.encode()

    def get(ref, transaction=None, **kwargs):
        assert transaction is tx
        assert not tx._write_pbs  # every read precedes all staged writes
        reads.append((ref.path, tx.id))
        assert ref.path in {conv.path, lease.path}
        row = before if ref.path == conv.path else lease_row
        return SimpleNamespace(exists=bool(row), to_dict=lambda: deepcopy(row), update_time=ADMITTED)

    def commit():
        commits.append(list(tx._write_pbs))
        if len(commits) == 1:
            assert len(tx._write_pbs) == 1
            assert tx._write_pbs[0].update.name.endswith(conv.path)
            lease_row.update(token='new-owner', until=NOW + timedelta(minutes=4))
            raise Aborted('synthetic concurrent lease acquire/renew')
        assert not tx._write_pbs  # retry sees live owner and stages nothing

    monkeypatch.setattr(DocumentReference, 'get', get)
    monkeypatch.setattr(tx, '_begin', begin)
    monkeypatch.setattr(tx, '_commit', commit)

    @firestore.transactional
    def run(transaction):
        if path == 'stamp':
            return recovery._stamp_processing_admission_if_absent_txn(transaction, conv, NOW)
        if path == 'unstampable':
            return recovery._complete_unstampable_orphan_conversation_txn(
                transaction, conv, NOW - timedelta(minutes=15), now=NOW
            )
        return recovery._complete_orphan_conversation_txn(transaction, conv, ADMITTED, NOW)

    try:
        assert not run(tx)
        assert len(commits) == 2
        assert reads == [
            (conv.path, b'synthetic-attempt-1'),
            (lease.path, b'synthetic-attempt-1'),
            (conv.path, b'synthetic-attempt-2'),
            (lease.path, b'synthetic-attempt-2'),
        ]
        assert before['status'] == 'processing'
    finally:
        client.close()
