"""Synthetic metadata behavior; real canonical resolver, no AST copies or PCM."""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from copy import deepcopy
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
    WindowAuthority,
)
from utils.other.playback_identity import resolve_sources, source_fingerprint

BASE = datetime(2025, 1, 1, tzinfo=timezone.utc)
T = BASE.timestamp()


def at(seconds):
    return BASE + timedelta(seconds=seconds)


def origin(file, recording):
    # Injected pure fixture; production must bind outline.playback_origin.
    return datetime.fromtimestamp(file['playback_start'], timezone.utc)


def chunk(index=0, *, start=0, duration=10, store='sync'):
    return {
        'bucket': 'synthetic',
        'path': 'fixture/object-' + str(index),
        'generation': 1,
        'timestamp': T + start,
        'size': 32,
        'crc32c': 'fixture',
        'span': {'start': T + start, 'samples': duration * 16000, 'sample_rate': 16000},
        'is_batch': store == 'batch',
    }


class Fixture:
    def __init__(self, count=1, inspected=None):
        self.clock = 0
        self.reads, self.lists, self.resolutions = [], [], []
        self.listed = [chunk(i, start=i * 10) for i in range(inspected or count)]
        originals = []
        for i in range(count):
            c = self.listed[i]
            originals.append(
                {
                    'id': 'file-' + str(i),
                    'duration': 10,
                    'playback_start': T + i * 10,
                    'chunk_timestamps': [c['timestamp']],
                    'source_fingerprint': source_fingerprint([c]),
                }
            )
        self.docs = {
            'derived': {
                'id': 'derived',
                'audio_files': [
                    dict(f, id='alias-' + f['id'], recording_id='source', recording_file_id=f['id']) for f in originals
                ],
                'recording_pieces': [
                    {'recording_id': 'source', 'audio_file_id': f['id'], 'start': 0, 'end': 10} for f in originals
                ],
            },
            'source': {
                'id': 'source',
                'recording': True,
                'audio_files': originals,
                'claims': [{'conversation_id': 'derived', 'start': at(0), 'end': at(count * 10)}],
            },
        }
        self.revisions = {'derived': 'owner-v1', 'source': 'source-v1'}
        self.limits = Limits(
            aliases=256,
            pieces=1500,
            sources=8,
            documents=64,
            batch_size=8,
            listing_pages=16,
            page_size=512,
            inspected_objects=4096,
        )

    def read(self, uid, ids, deadline):
        assert uid == 'owner'
        self.reads.append(ids)
        return {cid: DocumentSnapshot(self.revisions[cid], deepcopy(self.docs[cid])) for cid in ids}

    def listing(self, uid, rid, cursor, size, deadline):
        self.lists.append((rid, cursor))
        return ListingPage(tuple(deepcopy(self.listed)))

    def resolve(self, file, chunks):
        self.resolutions.append(file['id'])
        return resolve_sources(file, chunks)

    def build(self, **kwargs):
        args = dict(
            uid='owner',
            conversation_id='derived',
            budget=MetadataBudget(30, self.limits, lambda: self.clock),
            read_documents=self.read,
            list_page=self.listing,
            resolve_sources=self.resolve,
            playback_origin=origin,
            primary_bucket='synthetic',
            allowed_buckets={'synthetic'},
            enabled_stores={'sync', 'batch'},
        )
        args.update(kwargs)
        return SpeakerSourceInventory(**args)

    def restamp(self):
        for original, alias in zip(self.docs['source']['audio_files'], self.docs['derived']['audio_files']):
            relevant = [c for c in self.listed if c['timestamp'] in original['chunk_timestamps']]
            original['source_fingerprint'] = alias['source_fingerprint'] = source_fingerprint(relevant)


class SpeakerSourceInventoryTests(unittest.TestCase):
    def setUp(self):
        # Any accidental socket/provider connection in the entire behavioral test fails.
        for name in ('create_connection',):
            p = patch.object(socket, name, side_effect=AssertionError('network/provider forbidden'))
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(socket.socket, 'connect', side_effect=AssertionError('network/provider forbidden'))
        p.start()
        self.addCleanup(p.stop)

    def test_authority_original_chunk_and_cache_are_immutable(self):
        f = Fixture()
        f.docs['derived']['recording_pieces'][0].update(start=2, end=8)
        inv = f.build().prepare()
        a = inv.authorize_window('segment', (T + 3, T + 6), store='sync')
        key = inv.chunks_for(a)[0]
        self.assertEqual(key.metadata_json, inv.chunks_for(a)[0].metadata_json)
        self.assertIn('"samples":160000', key.metadata_json)  # Full object, never narrowed.
        self.assertTrue(inv.cache_key(a).startswith('speaker-source-v1:'))
        with self.assertRaises(FrozenInstanceError):
            key.generation = 4
        f.listed[0]['generation'] = 8
        self.assertEqual(key.generation, 1)
        with self.assertRaises(InventoryRefusal):
            inv.authorize_window('outside', (T + 1, T + 3), store='sync')

    def test_139_aliases_437_objects_one_source_read_and_list(self):
        f = Fixture(139, 437)
        inv = f.build().prepare()
        self.assertEqual(f.reads, [('derived',), ('source',)])
        self.assertEqual(f.lists, [('source', None)])
        self.assertEqual(len(inv.routes), 139)
        self.assertEqual(sum(len(r.objects) for r in inv.routes), 139)
        self.assertEqual(inv.budget.inspected_objects, 437)
        authorities = [inv.authorize_window(str(i), (T + i * 10, T + i * 10 + 5), store='sync') for i in range(139)]
        inv.revalidate(authorities, boundary='placement')
        inv.revalidate(authorities, boundary='before-fetch')
        self.assertEqual(f.reads, [('derived',), ('source',), ('derived', 'source'), ('derived', 'source')])
        self.assertEqual(inv.budget.documents, 6)
        self.assertEqual(len(f.lists), 1)

    def test_claim_piece_source_and_owner_deletions_intersect_without_tolerance(self):
        f = Fixture()
        f.docs['derived']['recording_pieces'][0].update(start=1, end=9)
        f.docs['source']['claims'][0].update(start=at(2), end=at(8))
        f.docs['source']['deleted_spans'] = [{'start': at(4), 'end': at(5)}]
        f.docs['derived']['deleted_spans'] = [{'start': at(6), 'end': at(7)}]
        inv = f.build().prepare()
        self.assertEqual(inv.routes[0].intervals, ((T + 2, T + 4), (T + 5, T + 6), (T + 7, T + 8)))
        for a, b in [(1, 3), (3, 5), (5, 7), (7, 9), (2 - 0.0001, 3)]:
            with self.subTest(a=a, b=b), self.assertRaises(InventoryRefusal):
                inv.authorize_window('s', (T + a, T + b), store='sync')
        inv.authorize_window('s', (T + 2, T + 4), store='sync')

    def test_contiguous_same_file_pieces_union_not_gaps(self):
        f = Fixture()
        p = f.docs['derived']['recording_pieces'][0]
        p['end'] = 5
        f.docs['derived']['recording_pieces'].append(dict(p, start=5, end=10))
        inv = f.build().prepare()
        inv.authorize_window('s', (T, T + 10), store='sync')
        self.assertEqual(len(inv.routes), 1)

    def test_malformed_owner_source_alias_claim_piece_and_deletion_refuse(self):
        mutations = [
            lambda f: f.docs.update(derived=None),
            lambda f: f.docs['derived'].update(deleted=True),
            lambda f: f.docs['derived'].update(is_locked=True),
            lambda f: f.docs['derived'].update(uid='intruder'),
            lambda f: f.docs.update(source=None),
            lambda f: f.docs['source'].update(deleted=True),
            lambda f: f.docs['source'].update(is_locked=True),
            lambda f: f.docs['source'].update(recording=False),
            lambda f: f.docs['source'].update(claims=[]),
            lambda f: f.docs['source']['claims'][0].update(conversation_id='other'),
            lambda f: f.docs['source']['claims'][0].update(start='invalid'),
            lambda f: f.docs['source'].update(audio_files=[]),
            lambda f: f.docs['derived'].update(recording_pieces=None),
            lambda f: f.docs['derived']['audio_files'][0].pop('recording_id'),
            lambda f: f.docs['derived']['recording_pieces'][0].update(end=11),
            lambda f: f.docs['derived']['recording_pieces'][0].update(start=float('nan')),
            lambda f: f.docs['source'].update(deleted_spans={'relative': []}),
            lambda f: f.docs['derived'].update(deleted_spans=[{'start': 1, 'end': 2}]),
            lambda f: f.docs['derived']['audio_files'][0].update(source_fingerprint='wrong'),
            lambda f: f.revisions.update(source=''),
        ]
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                f = Fixture()
                mutate(f)
                inv = f.build()
                with self.assertRaises(InventoryRefusal):
                    inv.prepare()
                self.assertEqual(inv.routes, ())

    def test_canonical_generation_change_refuses(self):
        f = Fixture()
        f.listed[0]['generation'] = 2
        with self.assertRaises(InventoryRefusal):
            f.build().prepare()

    def test_raw_projection_unknown_bucket_and_invalid_spans_refuse(self):
        for extra in [
            {'raw_source_start': T},
            {'raw_offset_samples': 0},
            {'projection_id': 'p'},
            {'receipt_id': 'r'},
            {'frame_id': 'f'},
            {'bucket': 'other'},
            {'generation': 0},
            {'generation': '1'},
            {'span': None},
            {'span': {'start': T, 'samples': 0, 'sample_rate': 16000}},
            {'is_batch': 'sync'},
        ]:
            with self.subTest(extra=extra):
                f = Fixture()
                f.listed[0].update(extra)
                f.restamp()
                with self.assertRaises(InventoryRefusal):
                    f.build().prepare()

    def test_identity_preserves_bucket_generation_and_store(self):
        keys = []
        for extra, buckets in [
            ({}, {'synthetic'}),
            ({'generation': 2}, {'synthetic'}),
            ({'bucket': 'other'}, {'other'}),
            ({'is_batch': True}, {'synthetic'}),
        ]:
            f = Fixture()
            f.listed[0].update(extra)
            f.restamp()
            inv = f.build(primary_bucket=next(iter(buckets)), allowed_buckets=buckets).prepare()
            store = 'batch' if extra.get('is_batch') else 'sync'
            a = inv.authorize_window('s', (T, T + 2), store=store)
            keys.append(inv.cache_key(a))
        self.assertEqual(len(set(keys)), 4)

    def test_simultaneous_independent_donors_are_ambiguous(self):
        f = Fixture()
        f.docs['other'] = deepcopy(f.docs['source'])
        f.docs['other']['id'] = 'other'
        f.revisions['other'] = 'other-v1'
        f.docs['derived']['audio_files'].append(
            dict(f.docs['derived']['audio_files'][0], id='second', recording_id='other')
        )
        f.docs['derived']['recording_pieces'].append(
            dict(f.docs['derived']['recording_pieces'][0], recording_id='other')
        )
        inv = f.build().prepare()
        with self.assertRaises(InventoryRefusal):
            inv.authorize_window('s', (T, T + 2), store='sync')

    def test_multi_file_window_refused_even_when_contiguous(self):
        inv = Fixture(2).build().prepare()
        with self.assertRaises(InventoryRefusal):
            inv.authorize_window('s', (T + 8, T + 12), store='sync')

    def test_stores_stay_separate_and_disabled_refuses(self):
        f = Fixture()
        f.listed[0]['is_batch'] = True
        f.restamp()
        inv = f.build().prepare()
        inv.authorize_window('s', (T, T + 1), store='batch')
        with self.assertRaises(InventoryRefusal):
            inv.authorize_window('s', (T, T + 1), store='sync')
        with self.assertRaises(InventoryRefusal):
            f.build(enabled_stores={'sync'}).prepare()

    def test_mutations_at_each_boundary_revoke_all_bindings(self):
        for boundary in ('before-fetch', 'after-fetch', 'cache-hit', 'after-embedding', 'before-projection'):
            for mutation in ('revision', 'deletion', 'missing', 'same_revision_changed_claim'):
                with self.subTest(boundary=boundary, mutation=mutation):
                    f = Fixture()
                    inv = f.build().prepare()
                    a = inv.authorize_window('s', (T, T + 1), store='sync')
                    if mutation == 'revision':
                        f.revisions['derived'] = 'owner-v2'
                    elif mutation == 'deletion':
                        f.docs['source']['deleted'] = True
                    elif mutation == 'missing':
                        f.docs['source'] = None
                    else:
                        f.docs['source']['claims'][0]['end'] = at(0.5)
                    with self.assertRaises(InventoryRefusal):
                        inv.revalidate([a], boundary=boundary)
                    with self.assertRaises(InventoryRefusal):
                        inv.cache_key(a)
                    self.assertEqual(inv.routes, ())

    def test_no_pending_authorities_still_refreshes(self):
        f = Fixture()
        inv = f.build().prepare()
        f.revisions['source'] = 'changed'
        with self.assertRaises(InventoryRefusal):
            inv.revalidate(boundary='before-projection')

    def test_foreign_or_forged_authority_is_not_evidence(self):
        inv = Fixture().build().prepare()
        a = inv.authorize_window('s', (T, T + 1), store='sync')
        forged = WindowAuthority(a.segment_id, a.window, a.route, a.snapshot_digest)
        with self.assertRaises(InventoryRefusal):
            inv.chunks_for(forged)

    def test_aggregate_limits_and_deadline_never_reset(self):
        for field, value in [('aliases', 1), ('pieces', 1), ('sources', 1), ('documents', 1), ('inspected_objects', 1)]:
            f = Fixture(2)
            if field == 'sources':
                # A zero limit is invalid at construction; exercise distinct-source cap separately below.
                continue
            f.limits = replace(f.limits, **{field: value})
            with self.subTest(field=field), self.assertRaises(InventoryRefusal):
                f.build().prepare()
        f = Fixture()
        f.limits = replace(f.limits, documents=3)
        inv = f.build().prepare()
        with self.assertRaises(InventoryRefusal):
            inv.revalidate(boundary='next')
        f = Fixture()
        inv = f.build().prepare()
        f.clock = 30
        with self.assertRaises(InventoryRefusal):
            inv.authorize_window('s', (T, T + 1), store='sync')

    def test_pagination_charges_inspected_and_rejects_cycles_and_overlarge_pages(self):
        f = Fixture()
        calls = []

        def pages(uid, rid, cursor, size, deadline):
            calls.append(cursor)
            return ListingPage(tuple(f.listed) if cursor is None else (), 'next' if cursor is None else None)

        inv = f.build(list_page=pages).prepare()
        self.assertEqual(calls, [None, 'next'])
        self.assertEqual(inv.budget.listing_pages, 2)
        f.limits = replace(f.limits, listing_pages=1)
        with self.assertRaises(InventoryRefusal):
            f.build(list_page=pages).prepare()
        with self.assertRaises(InventoryRefusal):
            f.build(list_page=lambda *args: ListingPage((), 'repeat')).prepare()
        with self.assertRaises(InventoryRefusal):
            f.build(list_page=lambda *args: ListingPage(tuple(f.listed * 513))).prepare()

    def test_failed_read_charges_attempt_and_revokes(self):
        f = Fixture()
        inv = f.build().prepare()

        def failed(*args):
            raise OSError('fixture failure')

        inv._read_documents = failed
        with self.assertRaises(InventoryRefusal):
            inv.revalidate(boundary='before-fetch')
        self.assertEqual(inv.budget.documents, 4)
        self.assertEqual(inv.routes, ())

    def test_exact_duplicate_aliases_and_pieces_deduplicate(self):
        f = Fixture()
        f.docs['derived']['audio_files'] *= 2
        f.docs['derived']['recording_pieces'] *= 2
        inv = f.build().prepare()
        self.assertEqual(len(inv.routes), 1)
        self.assertEqual(len(f.resolutions), 2)  # Original + alias, not repeated alias work.
        self.assertEqual(len(f.lists), 1)

    def test_source_cap_before_any_source_read_or_listing(self):
        f = Fixture()
        f.limits = replace(f.limits, sources=1)
        f.docs['derived']['audio_files'].append(
            dict(f.docs['derived']['audio_files'][0], id='second', recording_id='other')
        )
        f.docs['derived']['recording_pieces'].append(
            dict(f.docs['derived']['recording_pieces'][0], recording_id='other')
        )
        with self.assertRaises(InventoryRefusal):
            f.build().prepare()
        self.assertEqual(f.reads, [('derived',)])
        self.assertEqual(f.lists, [])

    def test_authority_count_is_bounded(self):
        f = Fixture()
        f.limits = replace(f.limits, authorities=1)
        inv = f.build().prepare()
        inv.authorize_window('one', (T, T + 1), store='sync')
        with self.assertRaisesRegex(InventoryRefusal, 'budget_authorities'):
            inv.authorize_window('two', (T, T + 1), store='sync')

    def test_deadline_after_callback_discards_inventory(self):
        f = Fixture()

        def slow(*args):
            f.clock = 31
            return f.listing(*args)

        inv = f.build(list_page=slow)
        with self.assertRaisesRegex(InventoryRefusal, 'deadline'):
            inv.prepare()
        self.assertEqual(inv.routes, ())

    def test_canonical_primary_bucket_omission_keeps_manifest_hash(self):
        f = Fixture()
        f.listed[0].pop('bucket')
        f.restamp()
        inv = f.build().prepare()
        key = inv.routes[0].objects[0]
        self.assertEqual(key.bucket, 'synthetic')
        self.assertNotIn('"bucket"', key.metadata_json)

    def test_callback_owned_documents_cannot_mutate_prepared_snapshot(self):
        f = Fixture()

        def live_read(uid, ids, deadline):
            return {cid: DocumentSnapshot(f.revisions[cid], f.docs[cid]) for cid in ids}

        def mutate_listing(*args):
            f.docs['derived']['recording_pieces'][0]['end'] = 1
            return f.listing(*args)

        inv = f.build(read_documents=live_read, list_page=mutate_listing).prepare()
        self.assertEqual(inv.routes[0].intervals, ((T, T + 10),))
        with self.assertRaises(InventoryRefusal):
            inv.revalidate(boundary='before-fetch')

    def test_missing_origin_refuses(self):
        with self.assertRaises(InventoryRefusal):
            Fixture().build(playback_origin=lambda *args: None).prepare()


if __name__ == '__main__':
    unittest.main()
