"""Synthetic float-clock metadata; no audio, sockets or real providers."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import time
from unittest.mock import patch
import zlib

import pytest

from database.audio_chunk_metadata import audio_chunk_entry
from models.conversation import Conversation
from models.transcript_segment import TranscriptSegment
from tests.unit import test_speaker_source_reader as fixtures
from tests.unit.test_speaker_source_integration import synthetic
from utils.conversations import speaker_resolution as stage
from utils.conversations import speaker_source_decode
from utils.conversations.audio_placement import AudioPlacement
from utils.conversations.speaker_source_context import SourceResolutionContext
from utils.conversations.speaker_source_integration import authorize_placements
from utils.conversations.speaker_source_inventory import InventoryRefusal
from utils.conversations.speaker_source_reader import ReaderLimits
from utils.other.playback_identity import source_fingerprint

ORIGIN = 1796406094.386296


def clock_fixture(second_start=1796406155.2662961):
    def metadata(chunks):
        for chunk, start, samples in zip(chunks, (ORIGIN, second_start), (974080, 970240)):
            chunk['timestamp'] = start
            chunk['span'] = dict(start=start, samples=samples, sample_rate=16000)

    with patch.object(fixtures, 'T', ORIGIN):
        return fixtures.Fixture(((0, 61), (61, 61)), mutate=metadata, limits=ReaderLimits(8, 128, 5_000_000, 5))


def segment(sid):
    return TranscriptSegment(
        id=sid,
        text='synthetic',
        speaker='SPEAKER_1',
        is_user=False,
        speaker_id_scope='sync:piece',
        start=0,
        end=3,
    )


def test_subsample_metadata_disagreement_abstains_before_reader():
    f = clock_fixture()
    assert ORIGIN + 974080 / 16000 == 1796406155.2662961
    assert Decimal('1796406155.2662961') - Decimal(str(ORIGIN)) - Decimal(974080) / 16000 == Decimal('1e-7')
    placements = {'bad': AudioPlacement((ORIGIN + 60.6, ORIGIN + 62.8), 'sync')}
    assert authorize_placements(f.inv, placements, [segment('bad')]) == {}
    assert f.fetches == [] and f.decodes == []
    # Preflight denial is not a read failure: independent windows stay usable.
    f.inv.authorize_window('independent', (ORIGIN + 1, ORIGIN + 2), store='sync')


def test_mixed_windows_only_exact_window_contributes_pcm():
    f = clock_fixture()
    placements = {
        'good': AudioPlacement((ORIGIN + 1, ORIGIN + 3), 'sync'),
        'bad': AudioPlacement((ORIGIN + 60.6, ORIGIN + 62.8), 'sync'),
    }
    authorities = authorize_placements(f.inv, placements, [segment('good'), segment('bad')])
    assert set(authorities) == {'good'}
    (clip,) = f.reader.read((authorities['good'],))
    assert clip.pcm == b'\x01\x00' * 32000
    assert clip.measured_window == (Decimal(str(ORIGIN)) + 1, Decimal(str(ORIGIN)) + 3)
    assert len(f.fetches) == len(f.decodes) == 1
    f.reader.validate_clips((clip,), boundary='synthetic-consume')


@pytest.mark.parametrize(
    'second_start', [ORIGIN + 60.881, ORIGIN + 60.879, ORIGIN + 60.88 + 1 / 16000, ORIGIN + 60.88 - 1 / 16000]
)
def test_real_gap_and_overlap_still_abstain(second_start):
    f = clock_fixture(second_start)
    placements = {'bad': AudioPlacement((ORIGIN + 60.6, ORIGIN + 62.8), 'sync')}
    assert authorize_placements(f.inv, placements, [segment('bad')]) == {}
    with pytest.raises(InventoryRefusal, match='metadata_gap_or_overlap'):
        f.reader.read((f.inv.authorize_window('bad', (ORIGIN + 60.6, ORIGIN + 62.8), store='sync'),))
    assert f.fetches == [] and f.decodes == []


def test_direct_reader_still_refuses_subsample_disagreement():
    f = clock_fixture()
    with pytest.raises(InventoryRefusal, match='metadata_gap_or_overlap'):
        f.reader.read((f.inv.authorize_window('bad', (ORIGIN + 60.6, ORIGIN + 62.8), store='sync'),))
    assert f.fetches == [] and f.decodes == []


def test_exact_fractional_contiguity_still_reads_both_objects():
    def metadata(chunks):
        for chunk in chunks:
            chunk['span']['samples'] = int(chunk['span']['samples'])

    f = fixtures.Fixture(((0, 1.25), (1.25, 1.25)), mutate=metadata)
    placement = {'s': AudioPlacement((fixtures.T + 0.5, fixtures.T + 2), 'sync')}
    authority = authorize_placements(f.inv, placement, [segment('s')])['s']
    (clip,) = f.reader.read((authority,))
    assert clip.pcm == b'\x01\x00' * 12000 + b'\x02\x00' * 12000
    assert clip.measured_window == (Decimal(fixtures.T) + Decimal('.5'), Decimal(fixtures.T) + 2)


def test_real_resolver_abstains_ambiguous_window_without_losing_source_custody(synthetic, monkeypatch):
    f, calls = synthetic
    origin = 1735689600.386296
    start = datetime.fromtimestamp(origin, timezone.utc)
    first = f.primary_blob
    first.name = first.name.rsplit('/', 1)[0] + '/' + str(origin) + '.opus'
    first.metadata.update(v2_start=repr(origin), v2_samples='78080')
    second = deepcopy(first)
    second.name = second.name.rsplit('/', 1)[0] + '/' + str(origin + 4.88) + '.opus'
    second.generation = 19
    second.metadata.update(v2_start=repr(origin + 4.88), v2_samples='81920')
    assert origin + 4.88 == float(second.metadata['v2_start'])
    f.storage.pages['primary', None] = ([first, second], None)
    entries = [audio_chunk_entry(b, source_identity=True, primary_bucket='primary') for b in (first, second)]
    source = f.firestore.documents['source']
    original = source['audio_files'][0]
    original.update(
        playback_start=origin,
        started_at=start,
        duration=10,
        chunk_timestamps=[e['timestamp'] for e in entries],
        chunk_spans=[
            {'start': e['span']['start'], 'end': e['span']['start'] + e['span']['samples'] / 16000} for e in entries
        ],
        source_fingerprint=source_fingerprint(entries),
    )
    source['claims'][0].update(start=start, end=start + timedelta(seconds=10))
    owner = f.firestore.documents['destination']
    owner['started_at'] = owner['created_at'] = start
    owner['finished_at'] = start + timedelta(seconds=10)
    owner['audio_files'][0].update(original)
    owner['audio_files'][0].update(
        id='alias', conversation_id='destination', recording_id='source', recording_file_id='original'
    )
    segments = [
        dict(
            id=sid,
            text='synthetic',
            speaker='SPEAKER_1',
            speaker_id=1,
            speaker_id_scope='sync:piece',
            is_user=False,
            start=a,
            end=b,
        )
        for sid, a, b in [('good', 1, 3), ('bad', 4, 7)]
    ]
    owner['transcript_segments'] = zlib.compress(json.dumps(segments).encode())
    f.conversation = Conversation(**{**owner, 'transcript_segments': segments, 'private_cloud_sync_enabled': True})
    monkeypatch.setattr(
        speaker_source_decode,
        'decode_bounded',
        lambda wire, **kw: b'\x01\x00' * json.loads(kw['key'].metadata_json)['span']['samples'],
    )
    grouped = {}
    original_grouping = stage.resolve_conversation_speakers

    def observe_grouping(segments, vectors, **kwargs):
        grouped['vectors'] = set(vectors)
        grouped['abstained'] = set(kwargs['abstained_segment_ids'])
        return original_grouping(segments, vectors, **kwargs)

    monkeypatch.setattr(stage, 'resolve_conversation_speakers', observe_grouping)
    context = SourceResolutionContext(firestore_client=f.firestore)
    before = [(s.id, s.text, s.start, s.end) for s in f.conversation.transcript_segments]
    stage._resolve(
        'owner',
        f.conversation,
        receipt={},
        deadline=time.monotonic() + 10,
        source_context=context,
        allow_owner_audio_repair=False,
    )
    assert len(calls) == len(f.storage.downloads) == 1
    assert grouped['vectors'] == {'good'}
    assert 'bad' in grouped['abstained'] and 'good' not in grouped['abstained']
    assert f.storage.downloads[0][1] == first.name
    assert context.fence is not None
    context.require_publish_allowed()
    assert f.conversation.speaker_resolution.status == 'unavailable'
    assert before == [(s.id, s.text, s.start, s.end) for s in f.conversation.transcript_segments]


def test_unsupported_sample_rate_is_not_authorized_for_16khz_reader():
    def metadata(chunks):
        chunks[0]['span']['sample_rate'] = 8000

    f = fixtures.Fixture(mutate=metadata)
    placements = {'s': AudioPlacement((fixtures.T, fixtures.T + 1), 'sync')}
    assert authorize_placements(f.inv, placements, [segment('s')]) == {}
    assert not f.fetches and not f.decodes


def test_exact_arithmetic_cannot_override_existing_float_refusal():
    origin = 1735689600.827036
    next_start = 1735689614.586661

    def metadata(chunks):
        for chunk, start, samples in zip(chunks, (origin, next_start), (220154, 16000)):
            chunk['timestamp'] = start
            chunk['span'] = dict(start=start, samples=samples, sample_rate=16000)

    with patch.object(fixtures, 'T', origin):
        f = fixtures.Fixture(((0, 14), (14, 14)), mutate=metadata)
    assert Decimal(str(origin)) + Decimal(220154) / 16000 == Decimal(str(next_start))
    assert origin + 220154 / 16000 < next_start
    placement = {'s': AudioPlacement((origin + 13, origin + 14.5), 'sync')}
    assert authorize_placements(f.inv, placement, [segment('s')]) == {}
    assert not f.fetches and not f.decodes


def test_gap_outside_trimmed_middle_still_denies_full_window():
    f = fixtures.Fixture(((0, 1), (2, 38)))
    placement = {'s': AudioPlacement((fixtures.T, fixtures.T + 40), 'sync')}
    assert authorize_placements(f.inv, placement, [segment('s')]) == {}
    assert not f.fetches and not f.decodes
