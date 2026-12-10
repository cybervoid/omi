"""Stdlib-only source-fence tests; no Firestore credentials or provider imports."""

import ast
import base64
import copy
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib

BACKEND = Path(__file__).resolve().parents[2]
from database import speaker_source_fence as fence

# Load current writer-local dependencies once, before patch.dict restores sys.modules.
from database import conversation_idle_policy, conversations_v3_fence, conversation_processing_result

STAMP = datetime(2026, 1, 1, tzinfo=timezone.utc)


class Snapshot:
    def __init__(self, exists=True, stamp=STAMP, data=None):
        self.exists = exists
        self.update_time = stamp if exists else None
        self.data = {'status': 'completed', 'transcript_segments': []} if data is None else data

    def to_dict(self):
        return copy.deepcopy(self.data) if self.exists else None


class Transaction:
    def __init__(self):
        self.staged = []
        self.reads = []

    def set(self, ref, data, **kwargs):
        self.staged.append((ref.path, data))

    update = set


class Ref:
    def __init__(self, client, path):
        self.client, self.path = client, path
        self._client = client

    def collection(self, name):
        return Ref(self.client, self.path + '/' + name)

    document = collection

    def get(self, *, transaction, retry='default', timeout=None):
        if transaction.staged:
            raise AssertionError('read after staging')
        transaction.reads.append((self.path, retry, timeout))
        snapshot = self.client.rows[self.path]
        if self.client.after_read:
            self.client.after_read(self.path)
        return snapshot


class Client:
    project = 'synthetic-project'
    _database_string = 'projects/synthetic-project/databases/synthetic-database'

    def __init__(self):
        self.rows = {
            'users/u/conversations/owner': Snapshot(),
            'users/u/conversations/source': Snapshot(),
            'users/u/conversations/alias': Snapshot(False),
            'deletion': Snapshot(False),
        }
        self.after_read = None

    def collection(self, name):
        return Ref(self, name)


def receipt(**kwargs):
    defaults = dict(
        uid='u',
        conversation_id='owner',
        versions=(
            fence.DocumentVersion('owner', True, STAMP),
            fence.DocumentVersion('source', True, STAMP),
            fence.DocumentVersion('alias', False, None),
        ),
        deadline=100.0,
        clock=lambda: 1.0,
    )
    defaults.update(kwargs)
    return fence.freeze_receipt(**defaults)


class FenceTests(unittest.TestCase):
    def setUp(self):
        self.client, self.tx = Client(), Transaction()
        self.client.rows['deletion'] = Snapshot(exists=False)

    def validate(self, value):
        fence.validate_in_transaction(value, transaction=self.tx, client=self.client, uid='u', conversation_id='owner')

    def test_exact_same_client_refs_and_bounded_reads(self):
        self.validate(receipt())
        self.assertEqual([r[0] for r in self.tx.reads], list(self.client.rows)[:3])
        self.assertTrue(all(retry is None and timeout == 5.0 for _, retry, timeout in self.tx.reads))
        self.assertEqual(self.tx.staged, [])

    def test_every_frozen_document_change_refuses(self):
        for name in ('owner', 'source', 'alias'):
            for mode in ('revision', 'existence'):
                with self.subTest(name=name, mode=mode):
                    self.setUp()
                    path = 'users/u/conversations/' + name
                    if name == 'alias':
                        self.client.rows[path] = Snapshot()
                    elif mode == 'revision':
                        self.client.rows[path] = Snapshot(stamp=STAMP + timedelta(microseconds=1))
                    else:
                        self.client.rows[path] = Snapshot(False)
                    with self.assertRaises(fence.SpeakerSourceFenceRefused):
                        self.validate(receipt())
                    self.assertFalse(self.tx.staged)

    def test_no_model_dictionary_authority_or_wrong_owner(self):
        for value in ({'uid': 'u', 'versions': []}, receipt(uid='other')):
            with self.assertRaises(fence.SpeakerSourceFenceRefused):
                self.validate(value)
        self.assertFalse(self.tx.reads)

    def test_receipt_is_frozen_and_versions_detached(self):
        versions = [fence.DocumentVersion('owner', True, STAMP)]
        value = receipt(versions=versions)
        versions.clear()
        self.assertEqual(len(value.versions), 1)
        with self.assertRaises(FrozenInstanceError):
            value.uid = 'other'

    def test_retry_and_document_budgets_shared_across_transactions(self):
        for settings, reason in (
            ({'max_attempts': 1}, 'source_replay_budget'),
            ({'max_document_reads': 3}, 'source_document_budget'),
        ):
            with self.subTest(reason=reason):
                value = receipt(**settings)
                self.validate(value)
                self.tx = Transaction()
                with self.assertRaisesRegex(fence.SpeakerSourceFenceRefused, reason):
                    self.validate(value)
                self.assertFalse(self.tx.reads)

    def test_failed_transport_attempt_is_charged(self):
        value = receipt(max_attempts=1)
        self.client.after_read = lambda _: (_ for _ in ()).throw(OSError('synthetic'))
        with self.assertRaises(OSError):
            self.validate(value)
        self.client.after_read = None
        with self.assertRaisesRegex(fence.SpeakerSourceFenceRefused, 'source_replay_budget'):
            self.validate(value)

    def test_deadline_during_read_refuses_without_staging(self):
        now = [1.0]
        value = receipt(clock=lambda: now[0])
        self.client.after_read = lambda _: now.__setitem__(0, 101.0)
        with self.assertRaisesRegex(fence.SpeakerSourceFenceRefused, 'source_deadline'):
            self.validate(value)
        self.assertFalse(self.tx.staged)
        self.assertEqual(len(self.tx.reads), 1)

    def test_transaction_timeout_starts_after_long_summary(self):
        now = [1.0]
        value = receipt(deadline=None, clock=lambda: now[0], transaction_timeout=5.0)
        now[0] = 10000.0  # Embedding and summary work do not spend the write budget.
        self.validate(value)
        self.assertTrue(all(timeout == 5.0 for _, _, timeout in self.tx.reads))
        self.tx = Transaction()
        now[0] += 6.0
        with self.assertRaisesRegex(fence.SpeakerSourceFenceRefused, 'source_deadline'):
            self.validate(value)
        self.assertFalse(self.tx.reads)

    def test_adapter_string_versions_preserve_exact_comparison(self):
        versions = [
            fence.DocumentVersion(v.conversation_id, v.exists, str(v.update_time) if v.exists else None)
            for v in receipt().versions
        ]
        self.validate(receipt(versions=versions))
        self.client.rows['users/u/conversations/source'] = Snapshot(stamp=STAMP + timedelta(microseconds=1))
        with self.assertRaisesRegex(fence.SpeakerSourceFenceRefused, 'source_revision_changed'):
            self.validate(receipt(versions=versions))

    def test_equivalent_concrete_clients_share_database_binding(self):
        value = fence.freeze_receipt(
            uid='u', conversation_id='owner', versions=receipt().versions, firestore_client=Client()
        )
        self.validate(value)
        self.assertEqual(len(self.tx.reads), 3)

    def test_lazy_proxy_binding_uses_reference_client_not_proxy_attributes(self):
        class Proxy:
            project = 'misleading-proxy-project'
            _database_string = 'misleading-proxy-database'

            def __init__(self, actual):
                self.actual = actual

            def collection(self, name):
                return self.actual.collection(name)

        proxy = Proxy(self.client)
        value = fence.freeze_receipt(
            uid='u', conversation_id='owner', versions=receipt().versions, firestore_client=proxy
        )
        self.assertEqual(value.database_identity, (self.client.project, self.client._database_string))
        proxy.actual = Client()  # Fresh concrete client, same effective database.
        fence.validate_in_transaction(value, transaction=self.tx, client=proxy, uid='u', conversation_id='owner')
        proxy.actual._database_string = 'projects/other/databases/other'
        with self.assertRaisesRegex(fence.SpeakerSourceFenceRefused, 'source_database_mismatch'):
            fence.validate_in_transaction(
                value, transaction=Transaction(), client=proxy, uid='u', conversation_id='owner'
            )

    def test_fake_without_database_identity_requires_exact_object(self):
        class FakeClient(Client):
            project = None
            _database_string = None

        self.client = FakeClient()
        value = fence.freeze_receipt(
            uid='u', conversation_id='owner', versions=receipt().versions, firestore_client=self.client
        )
        self.validate(value)
        self.client = FakeClient()
        with self.assertRaisesRegex(fence.SpeakerSourceFenceRefused, 'source_client_mismatch'):
            self.validate(value)

    def test_bound_database_identity_cannot_drift_on_same_client(self):
        value = fence.freeze_receipt(
            uid='u', conversation_id='owner', versions=receipt().versions, firestore_client=self.client
        )
        self.client._database_string = 'projects/synthetic-project/databases/other'
        with self.assertRaisesRegex(fence.SpeakerSourceFenceRefused, 'source_database_mismatch'):
            self.validate(value)
        self.assertFalse(self.tx.reads)

    def test_nanosecond_only_revision_change_refuses_for_raw_and_adapter_versions(self):
        class NanosecondStamp(datetime):
            def __new__(cls, nanos):
                instance = super().__new__(cls, 2026, 1, 1, tzinfo=timezone.utc)
                instance.nanos = nanos
                return instance

            def rfc3339(self):
                return '2026-01-01T00:00:00.' + str(self.nanos).zfill(9) + 'Z'

        old, changed = NanosecondStamp(1), NanosecondStamp(2)
        # Demonstrate the precise SDK hazard: inherited equality and str collapse.
        self.assertEqual(old, changed)
        self.assertEqual(str(old), str(changed))
        for adapter_stamp in (old, old.rfc3339()):
            with self.subTest(adapter_stamp=repr(adapter_stamp)):
                self.setUp()
                versions = [
                    fence.DocumentVersion('owner', True, STAMP),
                    fence.DocumentVersion('source', True, adapter_stamp),
                ]
                self.client.rows['users/u/conversations/source'] = Snapshot(stamp=old)
                self.validate(receipt(versions=versions))
                self.client.rows['users/u/conversations/source'] = Snapshot(stamp=changed)
                with self.assertRaisesRegex(fence.SpeakerSourceFenceRefused, 'source_revision_changed'):
                    self.validate(receipt(versions=versions))
                self.assertFalse(self.tx.staged)

    def test_none_is_legacy_noop(self):
        self.validate(None)
        self.assertFalse(self.tx.reads)

    def test_invalid_receipt_limits_and_versions_fail_closed(self):
        for kwargs in (
            {'versions': []},
            {'max_attempts': 0},
            {'max_document_reads': 2},
            {'deadline': float('inf')},
            {'deadline': 0.0},
            {'versions': [fence.DocumentVersion('source', True, STAMP)]},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(fence.SpeakerSourceFenceRefused):
                receipt(**kwargs)


def load_function(filename, name, namespace):
    # Execute actual writer body, stripping only unrelated module decorators.
    # This avoids importing production credentials and runs with strict fake refs.
    tree = ast.parse((BACKEND / 'database' / filename).read_text())
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    function.decorator_list = []
    module = ast.Module(
        body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), function],
        type_ignores=[],
    )
    exec(compile(ast.fix_missing_locations(module), filename, 'exec'), namespace)
    return namespace[name]


class MultipartFenceTests(unittest.TestCase):
    def test_parts_share_callback_read_budget_and_refuse_deletion(self):
        client, tx = Client(), Transaction()
        pid = 'a' * 64
        path = f'users/u/conversations/owner/transcript_parts/{pid}'
        client.rows[path] = Snapshot()
        bound = receipt(transcript_parts=[fence.TranscriptPartVersion(pid, STAMP)], max_document_reads=7)
        fence.validate_in_transaction(bound, transaction=tx, client=client, uid='u', conversation_id='owner')
        self.assertEqual(bound._budget.document_reads, 4)
        with self.assertRaisesRegex(fence.SpeakerSourceFenceRefused, 'source_document_budget'):
            fence.validate_in_transaction(bound, transaction=tx, client=client, uid='u', conversation_id='owner')
        client.rows[path] = Snapshot(False)
        with self.assertRaisesRegex(fence.SpeakerSourceFenceRefused, 'transcript_part_missing'):
            fence.validate_in_transaction(
                receipt(transcript_parts=[fence.TranscriptPartVersion(pid, STAMP)]),
                transaction=Transaction(),
                client=client,
                uid='u',
                conversation_id='owner',
            )


class WriterTests(unittest.TestCase):
    def setUp(self):
        self.client, self.tx = Client(), Transaction()
        self.client.rows['deletion'] = Snapshot(exists=False)
        self.observed = []
        self.conversations = SimpleNamespace(
            conversations_collection='conversations',
            is_soft_deleted=lambda d: bool(d.get('deleted')),
            decode_manual_speaker_assignments=lambda *a: {},
            apply_manual_assignments=lambda segments, _: segments,
            encode_conversation_for_write=lambda uid, data, level, **kw: data,
            invalidate_people_stats_cache=lambda _: None,
        )
        self.namespace = dict(
            firestore=SimpleNamespace(transactional=lambda fn: fn),
            get_firestore_client=lambda: self.client,
            db=self.client,
            run_transactional=lambda client, fn: fn(self.tx),
            transcript_pointer=SimpleNamespace(
                run_preloaded_transactional=lambda client, fn: fn(self.tx),
                TranscriptBlobAbsent=type('Absent', (Exception,), {}),
                TranscriptShredded=type('Shredded', (Exception,), {}),
            ),
            conversations=self.conversations,
            copy=copy,
            match_scores=SimpleNamespace(FIELD='scores'),
            account_deletion_document=lambda uid, **kw: Ref(self.client, 'deletion'),
            account_deletion_marker_blocks_access=lambda **kw: False,
            firestore_revision_datetime=lambda value: value,
            base64=base64,
            zlib=zlib,
            encrypt=lambda payload, uid: payload,
            MAX_DECODED_BYTES=16_000_000,
            MAX_ENCODED_BYTES=750_000,
            _ref=lambda uid, cid, client: Ref(client, 'users/u/conversations/' + cid),
            conversations_v3_fence=SimpleNamespace(current=lambda: None),
            bump_conversation_epoch=lambda *a, **kw: __import__('contextlib').nullcontext(),
            EpochWriter=SimpleNamespace(FINALIZATION_JOB='job'),
            terminal_settled=SimpleNamespace(serving=lambda uid: False),
            track_queue_transaction=lambda decorator: decorator,
            account_deletion_firestore_client=lambda **kw: self.client,
            _DeletionMarkerPresent=type('DeletionMarkerPresent', (ValueError,), {}),
            verification=SimpleNamespace(
                wait_for_deletion_marker=lambda *a: None, record_writer_result=lambda *a: None
            ),
            metrics=SimpleNamespace(
                **{
                    name: SimpleNamespace(inc=lambda: None)
                    for name in (
                        'REFUSED_MARKER_PRESENT',
                        'WRITER_FAILED',
                        'COMMITTED_MARKER_PRESENT',
                        'COMMITTED_MARKER_ABSENT',
                    )
                }
            ),
            transcript_multipart=SimpleNamespace(
                is_multipart=lambda value: False, InvalidMultipartTranscript=ValueError
            ),
            transcript_part_retirement=SimpleNamespace(plan_replacement=lambda *a, **kw: None),
            conversations_collection='conversations',
        )
        self.modules = {
            'database.speaker_source_fence': fence,
            'database.owner_identity_availability': SimpleNamespace(observe_safely=lambda *a: None),
            'database.recurring_voice_privacy': SimpleNamespace(filter_processing_write=lambda *a: None),
        }

    def call_writer(self, kind, value):
        if kind == 'evidence':
            fn = load_function('speaker_evidence.py', 'store_evidence', self.namespace)
            return fn(
                'u',
                'owner',
                SimpleNamespace(model_dump_json=lambda: '{}'),
                source_fence=value,
                expected_updated_at=STAMP,
                firestore_client=self.client,
            )
        if kind == 'identity':
            fn = load_function('speaker_resolution_updates.py', 'persist_speaker_resolution_if_current', self.namespace)
            return fn(
                'u',
                {'id': 'owner', 'transcript_segments': []},
                expected_updated_at=STAMP,
                source_fence=value,
                on_outcome=lambda *a: self.observed.append(a),
            )
        self.namespace['run_preloaded_transactional'] = lambda client, fn: fn(self.tx)
        fn = load_function('conversations.py', 'persist_processing_result_with_lifecycle', self.namespace)
        return fn('u', {'id': 'owner'}, source_fence=value)

    def test_all_writers_refuse_before_any_staging(self):
        for kind in ('lifecycle', 'identity', 'evidence'):
            for name in ('owner', 'source', 'alias'):
                with self.subTest(kind=kind, name=name):
                    self.setUp()
                    self.client.rows['users/u/conversations/' + name] = Snapshot(stamp=STAMP + timedelta(seconds=1))
                    with patch.dict(sys.modules, self.modules), self.assertRaises(fence.SpeakerSourceFenceRefused):
                        self.call_writer(kind, receipt())
                    self.assertFalse(self.tx.staged)
                    self.assertFalse(self.observed)

    def test_evidence_matching_fence_writes_only_child(self):
        with patch.dict(sys.modules, self.modules):
            self.call_writer('evidence', receipt())
        self.assertEqual([path for path, _ in self.tx.staged], ['users/u/conversations/owner/speaker_evidence/current'])
        self.assertEqual(len(self.tx.reads), 5)

    def test_evidence_existing_parent_revision_check_preserved(self):
        self.namespace['firestore_revision_datetime'] = lambda _: STAMP + timedelta(seconds=1)
        with patch.dict(sys.modules, self.modules), self.assertRaisesRegex(ValueError, 'source revision changed'):
            self.call_writer('evidence', receipt())
        self.assertFalse(self.tx.staged)

    def test_identity_matching_fence_writes_owner(self):
        with patch.dict(sys.modules, self.modules):
            result = self.call_writer('identity', receipt())
        self.assertTrue(result)
        self.assertEqual([path for path, _ in self.tx.staged], ['users/u/conversations/owner'])
        self.assertEqual(self.observed, [('cas_committed', 'done')])
        self.assertEqual(len(self.tx.reads), 5)

    def test_identity_existing_locked_check_preserved(self):
        self.client.rows['users/u/conversations/owner'].data['is_locked'] = True
        with patch.dict(sys.modules, self.modules):
            result = self.call_writer('identity', receipt())
        self.assertFalse(result)
        self.assertEqual(self.observed, [('cas_refused', 'locked')])
        self.assertFalse(self.tx.staged)

    def test_evidence_expired_during_old_parent_read_cannot_stage(self):
        now = [1.0]
        value = receipt(clock=lambda: now[0])
        count = [0]

        def after(_):
            count[0] += 1
            if count[0] == 5:
                now[0] = 101.0

        self.client.after_read = after
        with patch.dict(sys.modules, self.modules), self.assertRaisesRegex(
            fence.SpeakerSourceFenceRefused, 'source_deadline'
        ):
            self.call_writer('evidence', value)
        self.assertFalse(self.tx.staged)


if __name__ == '__main__':
    unittest.main()
