"""Use synthetic Firestore snapshots and Storage SDK fakes; no socket, audio or provider calls."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import socket
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib

# Import fixture dependencies during collection, not unittest's timed call phase.
# The official runner retains its unchanged per-test CPU guard.
from database.audio_chunk_metadata import audio_chunk_entry
from google.api_core.datetime_helpers import DatetimeWithNanoseconds
from models.conversation import Conversation
from utils.other import storage
from utils.other.playback_identity import source_fingerprint

from utils.conversations import speaker_source_adapter
from utils.conversations.speaker_source_adapter import InventoryRefusal, prepare_sources

BASE = datetime(2025, 1, 1, tzinfo=timezone.utc)
STAMP = BASE.timestamp()
PREFIX = 'chunks/owner/source/'


class FakeFirestore:
    def __init__(self, documents, update_time):
        self.documents = documents
        self.revisions = dict.fromkeys(documents, update_time)
        self.calls = []
        self.snapshots = {}

    def document(self, path):
        return SimpleNamespace(
            path=path,
            collection=lambda name: self.document(path + '/' + name),
            document=lambda name: self.document(path + '/' + name),
        )

    collection = document

    def get_all(self, references, **options):
        self.calls.append(([ref.path for ref in references], options))
        for ref in reversed(references):
            cid = ref.path.split('/')[-1]
            row = self.documents.get(cid)
            snapshot = SimpleNamespace(
                reference=ref,
                id=cid,
                exists=row is not None,
                update_time=self.revisions.get(cid),
                to_dict=lambda row=row: deepcopy(row),
            )
            self.snapshots[cid] = snapshot
            yield snapshot


class FakePageIterator:
    def __init__(self, records, next_token):
        self.next_page_token = None

        def pages():
            self.next_page_token = next_token
            yield iter(records)
            raise AssertionError('adapter implicitly requested another API page')

        self.pages = pages()


class FakeBucket:
    def __init__(self, client, name):
        self.client = client
        self.name = name

    def list_blobs(self, **options):
        self.client.listings.append((self.name, options))
        records, next_token = self.client.pages[self.name, options['page_token']]
        return FakePageIterator(records, next_token)

    def blob(self, path, *, generation):
        def download_as_bytes(**options):
            self.client.downloads.append((self.name, path, generation, options))
            return self.client.encoded

        return SimpleNamespace(download_as_bytes=download_as_bytes)


class FakeStorage:
    def __init__(self):
        self.pages = {}
        self.listings = []
        self.downloads = []
        self.encoded = b'encoded'

    def bucket(self, name):
        return FakeBucket(self, name)


def blob(bucket, *, path=PREFIX + str(STAMP) + '.opus.enc', stamp=STAMP, generation=17):
    return SimpleNamespace(
        name=path,
        bucket=SimpleNamespace(name=bucket),
        generation=generation,
        size=len(b'encoded'),
        md5_hash='synthetic-md5',
        crc32c='synthetic-crc',
        metadata={'v2_start': str(stamp), 'v2_samples': '160000', 'v2_sample_rate': '16000'},
    )


class SpeakerSourceAdapterTests(unittest.TestCase):
    def setUp(self):
        for holder, name in ((socket, 'create_connection'), (socket.socket, 'connect')):
            guard = patch.object(holder, name, side_effect=AssertionError('outbound connections forbidden'))
            guard.start()
            self.addCleanup(guard.stop)

        self.primary_blob = blob('primary')
        self.derived_blob = blob('derived-bucket', generation=18)
        entries = [
            audio_chunk_entry(item, source_identity=True, primary_bucket='primary')
            for item in (self.primary_blob, self.derived_blob)
        ]
        self.assertNotIn('bucket', entries[0])
        self.assertEqual(entries[1]['bucket'], 'derived-bucket')
        original = {
            'id': 'original',
            'uid': 'owner',
            'conversation_id': 'source',
            'started_at': BASE,
            'chunk_timestamps': [STAMP],
            'duration': 10,
            'source_fingerprint': source_fingerprint(entries),
        }
        alias = {
            **original,
            'id': 'alias',
            'conversation_id': 'destination',
            'recording_id': 'source',
            'recording_file_id': 'original',
        }
        segments = [{'id': 's', 'text': 'test contents', 'is_user': False, 'start': 1, 'end': 2}]
        owner = {
            'id': 'destination',
            'uid': 'owner',
            'created_at': BASE,
            'started_at': BASE,
            'finished_at': BASE + timedelta(seconds=10),
            'structured': {},
            'audio_files': [alias],
            'recording_pieces': [{'recording_id': 'source', 'audio_file_id': 'original', 'start': 0, 'end': 10}],
            'audio_timeline': {'version': 2},
            'transcript_segments': segments,
        }
        # begin_processing already changed Firestore update_time independently
        # of the loaded model. A compressed snapshot and plaintext model still bind.
        self.conversation = Conversation.model_validate({**owner, 'updated_at': BASE})
        owner['transcript_segments'] = zlib.compress(json.dumps(segments).encode())
        owner['transcript_segments_compressed'] = True
        source = {
            'id': 'source',
            'recording': True,
            'audio_files': [original],
            'claims': [{'conversation_id': 'destination', 'start': BASE, 'end': owner['finished_at']}],
            'transcript_segments': {'pointer_that_must_never_be_read': True},
        }
        revision = DatetimeWithNanoseconds.from_rfc3339('2025-01-01T00:00:01.000000001Z')
        self.firestore = FakeFirestore({'destination': owner, 'source': source}, revision)
        self.storage = FakeStorage()
        self.storage.pages['primary', None] = ([blob('primary', path=PREFIX + 'unrelated.meta')], 'next')
        self.storage.pages['primary', 'next'] = ([self.primary_blob], None)
        self.storage.pages['derived-bucket', None] = ([self.derived_blob], None)
        for item in (
            patch.object(storage, 'private_cloud_sync_bucket', 'primary'),
            patch.object(storage, '_get_storage_client', return_value=self.storage),
            patch.dict(
                'os.environ',
                {'BUCKET_AUDIO_DERIVED': 'derived-bucket', 'SPEAKER_SYNC_STORE_ENABLED': 'true'},
            ),
        ):
            item.start()
            self.addCleanup(item.stop)

    def prepare(self):
        return prepare_sources(
            'owner', self.conversation, firestore_client=self.firestore, deadline=time.monotonic() + 5
        )

    def multipart(self):
        from database import transcript_multipart as mp

        segments = [s.model_dump(mode='json') for s in self.conversation.transcript_segments]
        body = zlib.compress(json.dumps(segments).encode())
        key = mp.part_id(body)
        self.firestore.documents[key] = {'blob': body}
        self.firestore.revisions[key] = BASE
        manifest = {
            'format': mp.FORMAT,
            'conversation_id': self.conversation.id,
            'parts': [key],
            'tail': zlib.compress(b'[]'),
        }
        self.firestore.documents['destination']['transcript_segments'] = manifest
        return key, manifest

    def test_native_multipart_binds_loaded_model_and_child_versions(self):
        from utils.conversations.speaker_source_context import SourceResolutionContext

        key, _ = self.multipart()
        prepared = self.prepare()
        context = SourceResolutionContext()
        context.bind('owner', self.conversation.id, prepared)
        self.assertEqual(context.fence.transcript_parts[0].part_id, key)
        self.assertEqual(prepared.inventory.budget.documents, 3)
        self.assertEqual(len(prepared.transcript_parts), 1)
        self.assertEqual(self.storage.downloads, [])

    def test_native_encrypted_manifest_with_real_preloaded_transcript_binds(self):
        from database import transcript_multipart as mp
        from utils.conversations.speaker_source_context import SourceResolutionContext

        segments = [
            dict(
                self.conversation.transcript_segments[0].model_dump(mode='json'),
                id=f'synthetic-{i}',
                start=i / 10,
                end=(i + 1) / 10,
            )
            for i in range(97)
        ]
        row = self.firestore.documents['destination']
        self.conversation = Conversation.model_validate({**row, 'transcript_segments': segments})
        candidate = mp.prepare_write(
            'owner',
            {'id': 'destination', 'transcript_segments': segments},
            {},
            {'transcript_segments': b'x' * (mp.INLINE_TARGET + 1)},
        )
        row['transcript_segments'] = candidate['manifest']
        for key, body in candidate['writes'].items():
            self.firestore.documents[key] = {'blob': body}
            self.firestore.revisions[key] = BASE
        sources = self.prepare()
        context = SourceResolutionContext()
        context.bind('owner', 'destination', sources)
        self.assertEqual(len(context.fence.transcript_parts), len(candidate['writes']))
        self.assertTrue(context.publish_allowed)
        self.assertEqual(self.storage.downloads, [])

    def test_multipart_consumes_shared_document_budget_before_child_rpc(self):
        self.multipart()
        with patch.object(speaker_source_adapter, '_LIMITS', replace(speaker_source_adapter._LIMITS, documents=1)):
            with self.assertRaisesRegex(InventoryRefusal, 'budget_documents'):
                self.prepare()
        self.assertEqual(len(self.firestore.calls), 1)
        self.assertEqual(self.storage.listings, [])

    def test_multipart_native_reads_are_batched_and_complete(self):
        from database import transcript_multipart as mp

        row = self.firestore.documents['destination']
        segments = [
            dict(self.conversation.transcript_segments[0].model_dump(mode='json'), id=f's{i}') for i in range(17)
        ]
        self.conversation = Conversation.model_validate({**row, 'transcript_segments': segments})
        keys = []
        for segment in segments:
            body = zlib.compress(json.dumps([segment]).encode())
            key = mp.part_id(body)
            keys.append(key)
            self.firestore.documents[key] = {'blob': body}
            self.firestore.revisions[key] = BASE
        row['transcript_segments'] = {
            'format': mp.FORMAT,
            'conversation_id': 'destination',
            'parts': keys,
            'tail': zlib.compress(b'[]'),
        }
        prepared = self.prepare()
        self.assertEqual([len(paths) for paths, _ in self.firestore.calls], [1, 8, 8, 1, 1])
        self.assertEqual(prepared.inventory.budget.documents, 19)
        self.assertEqual(len(prepared.transcript_parts), 17)

    def test_native_multipart_rejects_changed_text_and_corrupt_or_missing_parts(self):
        from database import transcript_multipart as mp

        for failure in ('text', 'corrupt', 'missing', 'parent'):
            with self.subTest(failure=failure):
                key, manifest = self.multipart()
                if failure == 'text':
                    self.conversation.transcript_segments[0].text = 'Different input'
                elif failure == 'corrupt':
                    self.firestore.documents[key]['blob'] = b'corrupt'
                elif failure == 'missing':
                    del self.firestore.documents[key]
                else:
                    manifest['conversation_id'] = 'wrong-owner'
                with self.assertRaises((InventoryRefusal, mp.InvalidMultipartTranscript)):
                    self.prepare()
                self.conversation.transcript_segments[0].text = 'test contents'
                self.assertEqual(self.storage.downloads, [])

    def test_prepare_scopes_pages_and_keeps_both_bucket_identities(self):
        prepared = self.prepare()
        self.assertEqual(
            [paths for paths, _ in self.firestore.calls],
            [['users/owner/conversations/destination'], ['users/owner/conversations/source']],
        )
        self.assertIs(prepared.firestore_client, self.firestore)
        self.assertIs(prepared.snapshots['destination'], self.firestore.snapshots['destination'])
        self.assertIs(prepared.snapshots['source'], self.firestore.snapshots['source'])
        self.assertEqual(
            [(name, options['page_token']) for name, options in self.storage.listings],
            [('primary', None), ('primary', 'next'), ('derived-bucket', None)],
        )
        self.assertEqual(prepared.inventory.budget.listing_pages, 3)
        self.assertEqual(prepared.inventory.budget.inspected_objects, 3)
        for _, options in self.storage.listings:
            self.assertEqual(options['prefix'], PREFIX)
            self.assertEqual(options['page_size'], 512)
        for _, options in self.firestore.calls + self.storage.listings:
            self.assertIsNone(options['retry'])
            self.assertGreater(options['timeout'], 0)
            self.assertLessEqual(options['timeout'], 5)
        self.assertEqual(self.storage.downloads, [])
        authority = prepared.inventory.authorize_window('s', (STAMP + 1, STAMP + 2), store='sync')
        keys = prepared.inventory.chunks_for(authority)
        self.assertEqual(
            [(key.bucket, key.path, key.generation) for key in keys],
            [
                ('primary', self.primary_blob.name, 17),
                ('derived-bucket', self.derived_blob.name, 18),
            ],
        )
        self.assertNotIn('bucket', json.loads(keys[0].metadata_json))
        with self.assertRaisesRegex(InventoryRefusal, 'encoded_size_limit'):
            prepared.fetch_encoded(keys[1], 6, time.monotonic() + 2)
        with self.assertRaisesRegex(InventoryRefusal, 'unbound_object'):
            prepared.fetch_encoded(replace(keys[1], generation=19), 7, time.monotonic() + 2)
        self.assertEqual(self.storage.downloads, [])
        self.assertEqual(prepared.fetch_encoded(keys[1], 7, time.monotonic() + 2), b'encoded')
        name, path, generation, options = self.storage.downloads[0]
        self.assertEqual((name, path, generation), ('derived-bucket', self.derived_blob.name, 18))
        self.assertEqual(options['if_generation_match'], generation)
        self.assertIsNone(options['retry'])
        self.assertTrue(options['raw_download'])
        self.assertEqual((options['start'], options['end']), (0, 6))
        self.assertGreater(options['timeout'], 0)
        self.assertLessEqual(options['timeout'], 2)

    def test_source_nanosecond_revision_changes_revoke_invocation(self):
        from google.api_core.datetime_helpers import DatetimeWithNanoseconds

        prepared = self.prepare()
        snapshot = prepared.snapshots['source']
        self.firestore.revisions['source'] = DatetimeWithNanoseconds.from_rfc3339('2025-01-01T00:00:01.000000002Z')
        with self.assertRaisesRegex(InventoryRefusal, 'authority_changed'):
            prepared.inventory.revalidate(boundary='before-fetch')
        self.assertIs(prepared.snapshots['source'], snapshot)
        self.assertEqual(self.storage.downloads, [])

    def test_stale_model_is_refused_before_source_reads_or_listing(self):
        owner = self.firestore.documents['destination']
        for field, value in (
            ('audio_files', []),
            ('audio_timeline', {'version': 1}),
            ('recording_pieces', []),
            ('started_at', BASE + timedelta(seconds=1)),
            ('transcript_segments', [{'id': 's', 'text': 'changed', 'is_user': False, 'start': 1, 'end': 2}]),
        ):
            with self.subTest(field=field), patch.dict(owner, {field: value}):
                self.firestore.calls.clear()
                with self.assertRaisesRegex(InventoryRefusal, 'owner_input_changed'):
                    self.prepare()
                self.assertEqual(len(self.firestore.calls), 1)
                self.assertEqual(self.storage.listings, [])

    def test_missing_revision_does_not_fall_back_to_model_update_time(self):
        self.firestore.revisions['destination'] = None
        with self.assertRaisesRegex(InventoryRefusal, 'missing_revision'):
            self.prepare()
        self.assertEqual(self.storage.listings, [])

    def test_pointer_or_wrong_owner_is_refused_without_initiating_other_reads(self):
        owner = self.firestore.documents['destination']
        for metadata, reason in (
            ({'uid': 'other'}, 'wrong_document'),
            ({'transcript_segments': {'unloaded': True}}, 'unsupported_transcript_pointer'),
        ):
            with self.subTest(reason=reason), patch.dict(owner, metadata):
                self.firestore.calls.clear()
                with self.assertRaisesRegex(InventoryRefusal, reason):
                    self.prepare()
                self.assertEqual(len(self.firestore.calls), 1)
                self.assertEqual(self.storage.listings, [])

    def test_projection_or_disabled_store_is_refused_without_media_fetch(self):
        self.primary_blob.metadata['framed_receipt'] = '{}'
        with self.assertRaisesRegex(InventoryRefusal, 'unsupported_raw_projection'):
            self.prepare()
        del self.primary_blob.metadata['framed_receipt']
        with patch.dict('os.environ', {'SPEAKER_SYNC_STORE_ENABLED': 'false'}):
            with self.assertRaisesRegex(InventoryRefusal, 'disabled_store'):
                self.prepare()
        self.assertEqual(self.storage.downloads, [])

    def test_invalid_listing_scope_or_repeated_token_fails_closed(self):
        with patch.dict(self.storage.pages, {('primary', 'next'): ([], 'next')}):
            with self.assertRaisesRegex(InventoryRefusal, 'listing_cursor_cycle'):
                self.prepare()
        self.primary_blob.name = 'chunks/owner/sibling/123.opus.enc'
        with self.assertRaisesRegex(InventoryRefusal, 'wrong_object_path'):
            self.prepare()
        self.assertEqual(self.storage.downloads, [])

    def test_invalid_size_or_deadline_never_triggers_a_second_download(self):
        prepared = self.prepare()
        key = prepared.inventory.routes[0].objects[0]
        with self.assertRaisesRegex(InventoryRefusal, 'deadline'):
            prepared.fetch_encoded(key, 7, time.monotonic() - 1)
        self.assertEqual(self.storage.downloads, [])
        self.storage.encoded = b'wrong generation or size'
        with self.assertRaisesRegex(InventoryRefusal, 'encoded_size_changed'):
            prepared.fetch_encoded(key, 7, time.monotonic() + 1)
        self.assertEqual(len(self.storage.downloads), 1)

    def test_unknown_entries_consume_inspection_budget_across_buckets(self):
        limits = replace(speaker_source_adapter._LIMITS, inspected_objects=2)
        with patch.object(speaker_source_adapter, '_LIMITS', limits):
            with self.assertRaisesRegex(InventoryRefusal, 'budget_inspected_objects'):
                self.prepare()
        self.assertEqual(
            [(name, options['page_size']) for name, options in self.storage.listings],
            [
                ('primary', 2),
                ('primary', 1),
            ],
        )
        self.assertEqual(self.storage.downloads, [])

    def test_page_budget_stops_before_requesting_a_further_page(self):
        limits = replace(speaker_source_adapter._LIMITS, listing_pages=2)
        with patch.object(speaker_source_adapter, '_LIMITS', limits):
            with self.assertRaisesRegex(InventoryRefusal, 'budget_listing_pages'):
                self.prepare()
        self.assertEqual(len(self.storage.listings), 2)
        self.assertEqual(self.storage.downloads, [])

    def test_manual_identity_overlay_does_not_authorize_changed_capture_inputs(self):
        segment = self.conversation.transcript_segments[0]
        segment.speaker = 'SPEAKER_07'
        segment.speaker_id = 7
        segment.person_id = 'manual-person'
        segment.speaker_label_source = 'manual'
        self.prepare()
        segment.audio_capture_start = STAMP + 1
        with self.assertRaisesRegex(InventoryRefusal, 'owner_input_changed'):
            self.prepare()
