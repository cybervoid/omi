"""Real retained planner -> native projection commit, buffered strict SDK transactions."""

from copy import deepcopy

import pytest
from google.api_core.exceptions import Aborted

from database import conversations_v3 as store, conversations_v3_leases as leases
from tests.unit.fixtures.strict_firestore_transaction import (
    StrictFirestore,
    StrictFirestoreDocument,
    StrictFirestoreTransaction,
)
from tests.unit.test_conversations_v3_retained_proof import fixture, audio, ids, NOW
from utils.conversations.v3 import planner


class BufferedTransaction(StrictFirestoreTransaction):
    def __init__(self, database):
        super().__init__(database, require_begun=True)
        self._max_attempts = 3
        self.pending, self.versions = [], {}

    def _clean_up(self):
        super()._clean_up()
        self.pending, self.versions = [], {}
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
        db = self._database
        if db.before_commit:
            callback, db.before_commit = db.before_commit, None
            callback()
        for path, revision in self.versions.items():
            if db.revisions.get(path, 1) != revision:
                db.aborts += 1
                raise Aborted('synthetic source conflict')
        for op, ref, data, kwargs in self.pending:
            if op == 'delete':
                StrictFirestoreTransaction.delete(self, ref)
            else:
                getattr(StrictFirestoreTransaction, op)(self, ref, data, **kwargs)
            db.revisions[ref.path] = db.revisions.get(ref.path, 1) + 1
        db.commits += 1
        if db.after_commit:
            callback, db.after_commit = db.after_commit, None
            callback()


class BufferedStore(StrictFirestore):
    def __init__(self):
        super().__init__(require_begun=True)
        self.revisions = {}
        self.before_commit = self.after_commit = None
        self.aborts = self.commits = 0

    def transaction(self, max_attempts=None):
        tx = BufferedTransaction(self)
        self.transactions.append(tx)
        return tx


@pytest.fixture
def boundary(monkeypatch):
    db = BufferedStore()
    original = StrictFirestoreDocument.get

    def read(ref, transaction=None, **kwargs):
        snapshot = original(ref, transaction=transaction, **kwargs)
        snapshot.reference = ref
        snapshot.update_time = db.revisions.get(ref.path, 1)
        if transaction is not None:
            transaction.versions[ref.path] = snapshot.update_time
        return snapshot

    monkeypatch.setattr(StrictFirestoreDocument, 'get', read)
    monkeypatch.setattr(store, 'encrypt', lambda value, uid: value)
    monkeypatch.setattr(store.conversations, '_prepare_conversation_for_write', lambda row, *a, **kw: deepcopy(row))
    return db


def plan(db, *, discard=True):
    window, old, recordings = fixture()
    uid = 'owner'
    source = recordings['r']
    source.update(status='completed', v3_pending=True)
    path = ('users', uid, 'conversations', 'r')
    card = (*path[:-1], old['id'])
    if not discard:
        source['audio_files'] = [audio('first-group')]
    db.rows[path], db.rows[card] = deepcopy(source), deepcopy(old)
    source['_v3_revision'] = old['_v3_revision'] = 1
    source['_v3_fence'] = store.source_fence(db.rows[path])
    candidate = planner.build(uid, window, recordings, old)
    token = leases.acquire(uid, 'builder', firestore_client=db)
    return uid, token, recordings, {old['id']: old}, candidate, path, card


def write(db, planned, rows=None):
    uid, token, recordings, existing, candidate, *_ = planned
    return store.commit_projection(uid, token, recordings, existing, rows or [candidate], [], firestore_client=db)


def change_manifest(db, path):
    db.rows[path]['audio_files'] = [audio('third-noncovering', 10, 10)]
    db.revisions[path] = db.revisions.get(path, 1) + 1


@pytest.mark.parametrize('race', ['before_transaction', 'sdk_replay'])
def test_covering_discard_is_fenced_against_later_noncovering_upload(boundary, race):
    db = boundary
    p = plan(db)
    assert ids(p[4]) == {'second-group'}
    before = deepcopy(db.rows[p[6]])
    if race == 'before_transaction':
        change_manifest(db, p[5])
    else:
        db.before_commit = lambda: change_manifest(db, p[5])
    with pytest.raises(store.Conflict, match='source_changed'):
        write(db, p)
    assert db.rows[p[6]] == before
    assert ids(db.rows[p[6]]) == {'first-group'}
    assert db.aborts == (race == 'sdk_replay')


def test_unchanged_covering_replacement_commits_without_serializing_stamp(boundary):
    db = boundary
    p = plan(db)
    assert write(db, p) == set()
    assert ids(db.rows[p[6]]) == {'second-group'}
    assert not any('_v3_exact_capture_input' in row for row in db.rows.values())


def test_unrelated_speech_race_still_commits_and_stays_pending(boundary):
    db = boundary
    p = plan(db, discard=False)
    assert not p[2]['r'].get('_v3_exact_capture_input')
    db.rows[p[5]]['transcript_segments'] = [{'text': 'synthetic new words'}]
    db.revisions[p[5]] = 2
    assert write(db, p) == {'r'}
    assert db.rows[p[5]]['v3_pending'] is True


@pytest.mark.parametrize('race', [False, True])
def test_between_batch_readback_cannot_refresh_a_discard_requirement(boundary, monkeypatch, race):
    db = boundary
    p = plan(db)
    # Place the retained discard in a later batch. A prefix may commit, but it must
    # not refresh the exact-input proof after a concurrent upload without replanning.
    monkeypatch.setattr(store, 'BATCH_MAX_WRITES', 3)
    prefix = {**deepcopy(p[4]), 'id': 'prefix', 'v3_recording_ids': [], 'recording_pieces': [], 'audio_files': []}
    if race:
        db.after_commit = lambda: change_manifest(db, p[5])
        with pytest.raises(store.Conflict, match='source_changed'):
            write(db, p, [prefix, p[4]])
        assert ids(db.rows[p[6]]) == {'first-group'}
        assert p[2]['r']['_v3_revision'] == 1
        assert (*p[5][:-1], 'prefix') in db.rows
    else:
        write(db, p, [prefix, p[4]])
        assert ids(db.rows[p[6]]) == {'second-group'}
        assert p[2]['r']['_v3_exact_capture_input'] is True
        assert p[2]['r']['_v3_revision'] > 1  # real between-batch readback
    assert db.commits >= 2  # lease acquisition plus a real projection batch
