"""Synthetic bytes only, real inventory/resolver, no network or live decoder."""

from copy import deepcopy
from dataclasses import replace, FrozenInstanceError
from datetime import datetime, timezone
from decimal import Decimal
import json
import socket
import unittest
from unittest.mock import patch

from utils.conversations.speaker_source_inventory import (
    DocumentSnapshot,
    InventoryRefusal,
    Limits,
    ListingPage,
    MetadataBudget,
    SpeakerSourceInventory,
)
from utils.conversations.speaker_source_reader import ReaderBudget, ReaderLimits, SpeakerSourceReader
from utils.other.playback_identity import resolve_sources, source_fingerprint

T = 1735689600


class Fixture:
    def __init__(self, spans=((0, 2),), *, store='sync', limits=None, mutate=None):
        self.now = 0
        self.fetches, self.decodes = [], []
        self.chunks = [
            dict(
                bucket='synthetic',
                path='encoded/' + str(i),
                generation=1,
                timestamp=T + start,
                size=4,
                is_batch=store == 'batch',
                span=dict(start=T + start, samples=seconds * 16000, sample_rate=16000),
            )
            for i, (start, seconds) in enumerate(spans)
        ]
        if mutate:
            mutate(self.chunks)
        duration = max(start + seconds for start, seconds in spans)
        original = dict(
            id='file',
            duration=duration,
            playback_start=T,
            chunk_timestamps=[c['timestamp'] for c in self.chunks],
            source_fingerprint=source_fingerprint(self.chunks),
        )
        self.docs = {
            'owner': dict(
                id='owner',
                audio_files=[dict(original, id='alias', recording_id='recording', recording_file_id='file')],
                recording_pieces=[dict(recording_id='recording', audio_file_id='file', start=0, end=duration)],
            ),
            'recording': dict(
                id='recording',
                recording=True,
                audio_files=[original],
                claims=[
                    dict(
                        conversation_id='owner',
                        start=datetime.fromtimestamp(T, timezone.utc),
                        end=datetime.fromtimestamp(T + duration, timezone.utc),
                    )
                ],
            ),
        }
        self.metadata = MetadataBudget(30, Limits(8, 8, 8, 2000, 8, 8, 100, 100), lambda: self.now)
        self.inv = SpeakerSourceInventory(
            uid='uid',
            conversation_id='owner',
            budget=self.metadata,
            read_documents=self.read_docs,
            list_page=lambda *args: ListingPage(tuple(deepcopy(self.chunks))),
            resolve_sources=resolve_sources,
            playback_origin=lambda f, r: datetime.fromtimestamp(f['playback_start'], timezone.utc),
            primary_bucket='synthetic',
            allowed_buckets={'synthetic', 'second'},
            enabled_stores={'sync', 'batch'},
        ).prepare()
        self.budget = ReaderBudget(self.metadata, limits or ReaderLimits(8, 128, 1000000, 5))
        self.reader = SpeakerSourceReader(
            inventory=self.inv, budget=self.budget, fetch_encoded=self.fetch, decode=self.decode
        )
        self.store = store

    def read_docs(self, uid, ids, deadline):
        return {cid: DocumentSnapshot('v1', deepcopy(self.docs[cid])) for cid in ids}

    def authority(self, start=0, end=1, segment='s'):
        return self.inv.authorize_window(segment, (T + start, T + end), store=self.store)

    def fetch(self, key, **kwargs):
        self.fetches.append(
            dict(
                bucket=key.bucket,
                path=key.path,
                generation=key.generation,
                max_bytes=kwargs['maximum_bytes'],
                deadline=kwargs['absolute_deadline'],
            )
        )
        return b'wire'

    def decode(self, encoded, **kwargs):
        self.decodes.append(kwargs)
        key = kwargs['key']
        index = self.chunks.index(json.loads(key.metadata_json))
        # Unique synthetic sample markers make clipping and order observable.
        return bytes([index + 1, 0]) * self.chunks[index]['span']['samples']


class SpeakerSourceReaderTests(unittest.TestCase):
    def setUp(self):
        for target, name in ((socket, 'create_connection'), (socket.socket, 'connect'), (socket.socket, 'connect_ex')):
            p = patch.object(target, name, side_effect=AssertionError('network forbidden'))
            p.start()
            self.addCleanup(p.stop)

    def assert_revoked(self, f, clips=()):
        self.assertFalse(f.reader._cache)
        with self.assertRaises(InventoryRefusal):
            f.inv.authorize_window('later', (T, T + 1), store=f.store)
        with self.assertRaises(InventoryRefusal):
            f.reader.validate_clips(clips, boundary='provider')

    def test_inward_clip_exact_identity_cache_and_measured_window(self):
        f = Fixture()
        a = f.authority(0.10001, 0.20001)
        (clip,) = f.reader.read((a,))
        self.assertEqual(len(clip.pcm), 1600 * 2 - 2)
        self.assertEqual(clip.measured_window, (Decimal(T) + Decimal('.1000625'), Decimal(T) + Decimal('.2')))
        self.assertEqual(clip.pcm, b'\x01\x00' * 1599)
        f.reader.read((a,))
        self.assertEqual(len(f.fetches), 1)
        self.assertEqual(len(f.decodes), 1)
        self.assertEqual(
            f.fetches[0], dict(bucket='synthetic', path='encoded/0', generation=1, max_bytes=4, deadline=30)
        )
        self.assertEqual(f.budget.download_attempts, 1)
        self.assertEqual(f.budget.encoded_bytes, 4)
        self.assertEqual(f.budget.pcm_bytes, 64000)
        self.assertGreater(f.metadata.documents, 10)
        self.assertEqual(f.reader.validate_clips((clip,), boundary='provider'), (clip,))
        with self.assertRaises(FrozenInstanceError):
            clip.pcm = b''

    def test_contiguous_objects_one_file_clip_without_padding_or_extra_samples(self):
        f = Fixture(((0, 2), (2, 2)))
        (clip,) = f.reader.read((f.authority(1, 3),))
        self.assertEqual(clip.pcm, b'\x01\x00' * 16000 + b'\x02\x00' * 16000)
        self.assertEqual(clip.measured_window, (Decimal(T + 1), Decimal(T + 3)))
        self.assertEqual(len(clip.objects), 2)
        self.assertEqual(len(f.fetches), 2)

    def test_batch_store_is_explicit_not_fallback(self):
        f = Fixture(store='batch')
        (clip,) = f.reader.read((f.authority(),))
        self.assertEqual(clip.objects[0].store, 'batch')
        self.assertEqual(f.decodes[0]['key'].store, 'batch')

    def test_multiple_segments_share_decode_but_keep_distinct_inward_clips(self):
        f = Fixture()
        one, two = f.reader.read((f.authority(0, 0.5, 'one'), f.authority(1, 2, 'two')))
        self.assertEqual((one.segment_id, two.segment_id), ('one', 'two'))
        self.assertEqual((len(one.pcm), len(two.pcm)), (16000, 32000))
        self.assertEqual(one.measured_window, (Decimal(T), Decimal(T) + Decimal('.5')))
        self.assertEqual(two.measured_window, (Decimal(T + 1), Decimal(T + 2)))
        self.assertEqual((len(f.fetches), len(f.decodes)), (1, 1))
        self.assertEqual(f.reader.validate_clips((one, two), boundary='provider'), (one, two))

    def test_untouched_objects_not_fetched(self):
        f = Fixture(((0, 2), (2, 2)))
        f.reader.read((f.authority(),))
        self.assertEqual([c['path'] for c in f.fetches], ['encoded/0'])

    def test_metadata_gap_and_overlap_refuse_before_fetch(self):
        for spans in (((0, 1), (2, 1)), ((0, 2), (1, 2))):
            f = Fixture(spans)
            with self.subTest(spans=spans), self.assertRaises(InventoryRefusal):
                f.reader.read((f.authority(0, 3),))
            self.assertEqual(f.fetches, [])
            self.assert_revoked(f)

    def test_short_long_odd_missing_mutable_decodes_revoke_earlier_evidence(self):
        for result in (b'', b'\x00' * 63998, b'\x00' * 64002, b'\x00' * 63999, None, bytearray(64000)):
            f = Fixture(((0, 2), (2, 2)))
            earlier = f.reader.read((f.authority(),))
            f.reader._decode = lambda *a, **k: result
            with self.subTest(length=None if result is None else len(result)), self.assertRaises(InventoryRefusal):
                f.reader.read((f.authority(2, 3, 'second'),))
            self.assert_revoked(f, earlier)

    def test_encoded_failure_sizes_types_and_attempt_charging(self):
        for result in (None, b'', b'large', bytearray(b'wire')):
            f = Fixture()
            f.reader._fetch = lambda key, **k: result
            with self.assertRaises(InventoryRefusal):
                f.reader.read((f.authority(),))
            self.assertEqual((f.budget.download_attempts, f.budget.encoded_bytes), (1, 4))
            self.assertEqual(f.decodes, [])
            self.assert_revoked(f)

    def test_failed_fetch_has_no_retry(self):
        f = Fixture()

        def fail(key, **kwargs):
            f.fetches.append(kwargs)
            raise TimeoutError('sensitive path must not escape')

        f.reader._fetch = fail
        with self.assertRaisesRegex(InventoryRefusal, '^reader_adapter_failure$'):
            f.reader.read((f.authority(),))
        self.assertEqual(len(f.fetches), 1)
        self.assertEqual((f.budget.download_attempts, f.budget.encoded_bytes), (1, 4))
        self.assert_revoked(f)

    def test_cumulative_attempt_encoded_and_pcm_limits(self):
        for limits, counter in (
            (ReaderLimits(1, 128, 1000000, 5), 'download_attempts'),
            (ReaderLimits(8, 4, 1000000, 5), 'encoded_bytes'),
            (ReaderLimits(8, 128, 64000, 5), 'pcm_bytes'),
        ):
            f = Fixture(((0, 2), (2, 2)), limits=limits)
            earlier = f.reader.read((f.authority(),))
            with self.subTest(counter=counter), self.assertRaisesRegex(InventoryRefusal, 'budget_' + counter):
                f.reader.read((f.authority(2, 3, 'second'),))
            self.assert_revoked(f, earlier)

    def test_deadline_after_fetch_decode_and_cache_lookup(self):
        for boundary in ('reader-after-fetch', 'reader-after-decode', 'reader-after-cache'):
            f = Fixture()
            a = f.authority()
            if boundary.endswith('cache'):
                f.reader.read((a,))
            real = f.inv.revalidate

            def refresh(authorities=(), *, boundary, target=boundary):
                if boundary == target:
                    f.now = 31
                return real(authorities, boundary=boundary)

            f.inv.revalidate = refresh
            with self.subTest(boundary=boundary), self.assertRaisesRegex(InventoryRefusal, 'deadline'):
                f.reader.read((a,))
            self.assert_revoked(f)

    def test_mutation_at_every_reader_boundary_revokes(self):
        for target in (
            'reader-before-read',
            'reader-before-cache',
            'reader-before-fetch',
            'reader-after-fetch',
            'reader-after-decode',
            'reader-after-read',
            'reader-after-cache',
        ):
            f = Fixture()
            a = f.authority()
            if target.endswith('cache') and target.startswith('reader-after'):
                f.reader.read((a,))
            real = f.inv.revalidate

            def refresh(authorities=(), *, boundary, target=target):
                if boundary == target:
                    f.docs['owner']['deleted'] = True
                return real(authorities, boundary=boundary)

            f.inv.revalidate = refresh
            with self.subTest(target=target), self.assertRaisesRegex(InventoryRefusal, 'authority_changed'):
                f.reader.read((a,))
            self.assert_revoked(f)

    def test_forged_foreign_authority_and_clip_refuse(self):
        for foreign in (False, True):
            f = Fixture()
            a = Fixture().authority() if foreign else replace(f.authority(), segment_id='forged')
            with self.assertRaises(InventoryRefusal):
                f.reader.read((a,))
            self.assertEqual(f.fetches, [])
        f = Fixture()
        (clip,) = f.reader.read((f.authority(),))
        with self.assertRaisesRegex(InventoryRefusal, 'unbound_reader_clip'):
            f.reader.validate_clips((replace(clip, pcm=b'forged'),), boundary='provider')
        self.assert_revoked(f)

    def test_later_owner_mutation_invalidates_earlier_clip(self):
        f = Fixture()
        clips = f.reader.read((f.authority(),))
        f.docs['recording']['claims'] = []
        with self.assertRaises(InventoryRefusal):
            f.reader.validate_clips(clips, boundary='provider')
        self.assert_revoked(f, clips)

    def test_duration_policy_refuses_without_io_and_empty_sample_refuses(self):
        f = Fixture(limits=ReaderLimits(8, 128, 1000000, 0.5))
        with self.assertRaisesRegex(InventoryRefusal, 'clip_duration_limit'):
            f.reader.read((f.authority(),))
        self.assertFalse(f.fetches)
        f = Fixture()
        with self.assertRaisesRegex(InventoryRefusal, 'empty_inward_clip'):
            f.reader.read((f.authority(0.000001, 0.000002),))

    def test_mismatched_budget_refused(self):
        f = Fixture()
        with self.assertRaisesRegex(InventoryRefusal, 'unshared_metadata_budget'):
            SpeakerSourceReader(inventory=f.inv, budget=Fixture().budget, fetch_encoded=f.fetch, decode=f.decode)

    def test_multi_segment_batch_is_atomic_on_later_contradiction(self):
        f = Fixture(((0, 2), (2, 2)))
        original = f.reader._decode
        f.reader._decode = lambda data, **k: original(data, **k) if k['key'].path.endswith('/0') else b''
        with self.assertRaises(InventoryRefusal):
            f.reader.read((f.authority(0, 1, 'one'), f.authority(2, 3, 'two')))
        self.assertFalse(f.reader._clips)
        self.assert_revoked(f)

    def test_output_issuance_bound_is_cumulative(self):
        f = Fixture()
        f.metadata.limits = replace(f.metadata.limits, authorities=2)
        a = f.authority()
        f.reader.read((a,))
        f.reader.read((a,))
        with self.assertRaisesRegex(InventoryRefusal, 'budget_reader_authorities'):
            f.reader.read((a,))

    def test_same_path_distinct_bucket_generation_and_store_do_not_alias(self):
        for field, value in (('bucket', 'second'), ('generation', 2), ('is_batch', True)):

            def mutate(chunks):
                chunks[1]['path'] = chunks[0]['path']
                chunks[1][field] = value

            f = Fixture(((0, 2), (2, 2)), mutate=mutate)
            (first,) = f.reader.read((f.authority(),))
            second_authority = f.inv.authorize_window(
                'second', (T + 2, T + 3), store='batch' if field == 'is_batch' else 'sync'
            )
            (second,) = f.reader.read((second_authority,))
            with self.subTest(field=field):
                self.assertEqual(len(f.fetches), 2)
                self.assertEqual(first.pcm, b'\x01\x00' * 16000)
                self.assertEqual(second.pcm, b'\x02\x00' * 16000)
                self.assertNotEqual(first.objects, second.objects)

    def test_same_physical_identity_contradictory_spans_revoke_prior_evidence(self):
        def mutate(chunks):
            chunks[1]['path'] = chunks[0]['path']

        f = Fixture(((0, 2), (2, 2)), mutate=mutate)
        earlier = f.reader.read((f.authority(),))
        with self.assertRaisesRegex(InventoryRefusal, 'contradictory_object_metadata'):
            f.reader.read((f.authority(2, 3, 'second'),))
        self.assertEqual(len(f.fetches), 1)
        self.assert_revoked(f, earlier)

    def test_raw_paths_and_projection_keys_never_reach_fetch(self):
        for path in ('raw-sync/owner/file', 'raw-mobile-batch/owner/file', 'record-wal/owner/file'):
            f = Fixture(mutate=lambda chunks: chunks[0].update(path=path))
            with self.assertRaisesRegex(InventoryRefusal, 'unsupported_reader_projection'):
                f.reader.read((f.authority(),))
            self.assertFalse(f.fetches)
        for field in ('raw_offset_samples', 'projection_offset', 'pcm_sha256'):
            with self.subTest(field=field), self.assertRaises(InventoryRefusal):
                Fixture(mutate=lambda chunks: chunks[0].update({field: 1}))

    def test_sample_rate_mismatch_never_reaches_fetch(self):
        f = Fixture(limits=ReaderLimits(8, 128, 1000000, 5, sample_rate=8000))
        with self.assertRaisesRegex(InventoryRefusal, 'unsupported_reader_span'):
            f.reader.read((f.authority(),))
        self.assertFalse(f.fetches)

    def test_duplicate_segments_refuse_and_oversize_request_is_bounded(self):
        f = Fixture()
        a = f.authority()
        with self.assertRaisesRegex(InventoryRefusal, 'duplicate_reader_segment'):
            f.reader.read((a, a))
        self.assertFalse(f.fetches)
        f = Fixture()
        f.metadata.limits = replace(f.metadata.limits, authorities=2)
        a = f.authority()
        consumed = []

        def endless():
            while True:
                consumed.append(1)
                yield a

        with self.assertRaisesRegex(InventoryRefusal, 'budget_reader_authorities'):
            f.reader.read(endless())
        self.assertEqual(len(consumed), 3)

    def pooled(self, f, cap=1000000):
        state = {'live': 0, 'reservations': [], 'releases': []}

        def reserve(count):
            state['reservations'].append(count)
            if state['live'] + count > cap:
                return False
            state['live'] += count
            return True

        def release(count):
            state['releases'].append(count)
            state['live'] -= count

        f.reader = SpeakerSourceReader(
            inventory=f.inv,
            budget=f.budget,
            fetch_encoded=f.fetch,
            decode=f.decode,
            reserve_pcm=reserve,
            release_pcm=release,
        )
        return state

    def test_shared_pool_reserves_once_per_decode_and_each_output_then_close_releases(self):
        f = Fixture()
        pool = self.pooled(f)
        a = f.authority()
        f.reader.read((a,))
        first = pool['live']
        self.assertEqual(first, 64000 + 64004)
        f.reader.read((a,))
        self.assertEqual(pool['live'], first + 64004)
        self.assertEqual(pool['reservations'].count(64000), 1)
        f.reader.close()
        self.assertEqual(pool['live'], 0)
        self.assertFalse(f.reader._cache)
        self.assertFalse(f.reader._clips)
        f.reader.close()
        self.assertEqual(len(pool['releases']), 1)
        # Closing PCM custody does not revoke authority needed by parent persistence.
        f.inv.revalidate((a,), boundary='before-persistence')

    def test_shared_pool_refusal_and_decode_failure_release_all_reservations(self):
        for cap in (1, 65000, 1000000):
            f = Fixture()
            pool = self.pooled(f, cap)
            if cap == 1000000:
                f.reader._decode = lambda *args, **kwargs: None
            with self.subTest(cap=cap), self.assertRaises(InventoryRefusal):
                f.reader.read((f.authority(),))
            self.assertEqual(pool['live'], 0)
            self.assert_revoked(f)
            f.reader.close()
            self.assertEqual(pool['live'], 0)

    def test_shared_pool_hooks_must_be_paired_and_clip_convenience_works(self):
        f = Fixture()
        with self.assertRaisesRegex(InventoryRefusal, 'unpaired_pcm_pool_hooks'):
            SpeakerSourceReader(
                inventory=f.inv, budget=f.budget, fetch_encoded=f.fetch, decode=f.decode, reserve_pcm=lambda n: True
            )
        pcm, measured = f.reader.clip(f.authority())
        self.assertEqual(pcm, b'\x01\x00' * 16000)
        self.assertEqual(measured, (Decimal(T), Decimal(T + 1)))
        f.reader.close()

    def test_decode_failure_and_deadline_consume_reserved_pcm(self):
        f = Fixture()

        def fail(data, **kwargs):
            raise ValueError('no codec')

        f.reader._decode = fail
        with self.assertRaises(InventoryRefusal):
            f.reader.read((f.authority(),))
        self.assertEqual(f.budget.pcm_bytes, 64000)
        self.assert_revoked(f)


if __name__ == '__main__':
    unittest.main()
