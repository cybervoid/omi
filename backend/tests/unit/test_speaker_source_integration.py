"""Actual V3 resolver path with synthetic SDK metadata, PCM and provider vectors."""

from copy import deepcopy
from dataclasses import replace
import logging
from datetime import timedelta
import json
import struct
import time
from types import SimpleNamespace
import zlib

import numpy as np
import pytest

from tests.unit import test_speaker_source_adapter as fixtures
from tests.unit.test_speaker_source_adapter import BASE, STAMP, PREFIX
from utils.conversations import lifecycle
from utils.conversations import speaker_resolution as stage
from utils.conversations import speaker_source_adapter as adapter
from utils.conversations import speaker_source_integration as integration
from utils.conversations import speaker_source_reader as source_reader
from utils.other import audio_chunks
from utils.conversations.audio_placement import AudioPlacement
from utils.conversations.speaker_source_context import SourceResolutionContext
from utils.other.playback_identity import source_fingerprint
from database.audio_chunk_metadata import audio_chunk_entry
from models.conversation import Conversation


@pytest.fixture
def synthetic(monkeypatch):
    f = fixtures.SpeakerSourceAdapterTests()
    f.setUp()
    try:
        # One encoded PCM object, not an overlapping replica. Bytes never leave
        # the fake SDK, and all socket routes remain traps from fixture setUp.
        f.primary_blob.name = PREFIX + str(STAMP) + '.opus'
        pcm = b'\x01\x00' * 160000
        wire = struct.pack('<II', 500, len(pcm)) + (b'\x01\x00x' * 500)
        f.primary_blob.size = len(wire)
        f.storage.encoded = wire
        from utils.other import storage

        monkeypatch.setattr(storage, 'decode_opus_to_pcm', lambda *a, **kw: pcm)
        f.storage.pages['primary', None] = ([f.primary_blob], None)
        f.storage.pages['derived-bucket', None] = ([], None)
        entry = audio_chunk_entry(f.primary_blob, source_identity=True, primary_bucket='primary')
        source = f.firestore.documents['source']['audio_files'][0]
        source['source_fingerprint'] = source_fingerprint([entry])
        source['chunk_spans'] = [{'start': STAMP, 'end': STAMP + 10}]
        owner = f.firestore.documents['destination']
        owner['audio_files'][0].update(source)
        owner['audio_files'][0].update(
            id='alias', conversation_id='destination', recording_id='source', recording_file_id='original'
        )
        segments = [
            {
                'id': 's',
                'text': 'test contents',
                'speaker': 'SPEAKER_1',
                'speaker_id': 1,
                'speaker_id_scope': 'sync:piece',
                'is_user': False,
                'start': 1.0,
                'end': 4.0,
            }
        ]
        owner['transcript_segments'] = zlib.compress(json.dumps(segments).encode())

        class Ref:
            def __init__(self, client, path):
                self._client, self.path = client, path

            def collection(self, name):
                return Ref(self._client, self.path + '/' + name)

            document = collection

        f.firestore.collection = lambda name: Ref(f.firestore, name)
        f.conversation = Conversation(**{**owner, 'transcript_segments': segments, 'private_cloud_sync_enabled': True})
        monkeypatch.setattr(stage, 'per_window_evidence', lambda *a: True)
        monkeypatch.setattr(stage, 'speaker_embedding_configured', lambda: True)
        monkeypatch.setattr(stage, 'load_voiceprints_for_resolution', lambda *a, **kw: {})
        calls = []
        monkeypatch.setattr(
            stage,
            'extract_embedding_from_bytes',
            lambda *a, **kw: calls.append(a[0]) or np.eye(1, 64, dtype=np.float32),
        )

        def forbidden(*a, **kw):
            raise AssertionError('legacy/cache/auxiliary route reached')

        monkeypatch.setattr(stage, 'download_speaker_embedding_cache', forbidden)
        monkeypatch.setattr(stage, 'upload_speaker_embedding_cache', forbidden)
        monkeypatch.setattr(stage, '_verified_read_session', forbidden)
        monkeypatch.setattr(stage, 'iter_audio_chunk_pcm', forbidden)
        yield f, calls
    finally:
        f.doCleanups()


class Binding:
    def __init__(self, client):
        self.firestore_client = client
        self.bound = None

    def bind(self, uid, cid, sources):
        self.bound = sources


def test_resolver_reads_real_authorized_alias_and_never_legacy_cache(synthetic):
    f, calls = synthetic
    context = SourceResolutionContext(firestore_client=f.firestore)
    raw = [(s.id, s.text, s.start, s.end, s.speaker_id_scope) for s in f.conversation.transcript_segments]
    stage._resolve(
        'owner',
        f.conversation,
        receipt={},
        deadline=time.monotonic() + 10,
        source_context=context,
        allow_owner_audio_repair=False,
    )
    assert context.fence is not None
    assert len(calls) == 1
    assert len(f.storage.downloads) == 1
    assert f.storage.downloads[0][:3] == ('primary', f.primary_blob.name, 17)
    assert raw == [(s.id, s.text, s.start, s.end, 'sync:piece') for s in f.conversation.transcript_segments]
    assert f.conversation.speaker_resolution is not None


def test_mutation_after_fake_embedding_refuses_projection(synthetic, monkeypatch):
    f, calls = synthetic
    context = SourceResolutionContext(firestore_client=f.firestore)

    def mutate(*a, **kw):
        f.firestore.revisions['source'] += timedelta(seconds=1)
        return np.eye(1, 64, dtype=np.float32)

    monkeypatch.setattr(stage, 'extract_embedding_from_bytes', mutate)
    before = f.conversation.model_dump()['transcript_segments']
    with pytest.raises(adapter.InventoryRefusal):
        stage._resolve(
            'owner',
            f.conversation,
            receipt={},
            deadline=time.monotonic() + 10,
            source_context=context,
            allow_owner_audio_repair=False,
        )
    assert f.conversation.model_dump()['transcript_segments'] == before


def test_missing_server_custody_never_reads_donor(synthetic):
    f, calls = synthetic
    stage._resolve('owner', f.conversation, receipt={}, deadline=time.monotonic() + 10)
    assert calls == [] and f.storage.downloads == [] and f.firestore.calls == []


def test_duplicate_segment_ids_refuse_before_any_io(synthetic):
    f, calls = synthetic
    f.conversation.transcript_segments.append(f.conversation.transcript_segments[0].model_copy())
    stage._resolve(
        'owner',
        f.conversation,
        receipt={},
        deadline=time.monotonic() + 10,
        source_context=SourceResolutionContext(firestore_client=f.firestore),
    )
    assert not calls and not f.firestore.calls


def test_sync_off_source_cannot_reach_legacy_resolver(synthetic, monkeypatch):
    f, calls = synthetic
    f.conversation.private_cloud_sync_enabled = False
    monkeypatch.setattr(stage, 'sync_off_enabled', lambda: True)
    monkeypatch.setattr(stage, 'batch_speakers_enabled', lambda *a: True)
    monkeypatch.setattr(stage, 'resolve_sync_off', lambda *a: pytest.fail('source bypass'))
    stage._resolve(
        'owner',
        f.conversation,
        receipt={},
        deadline=time.monotonic() + 10,
        source_context=SourceResolutionContext(firestore_client=f.firestore),
    )
    assert not calls and not f.firestore.calls


def test_manual_receipt_race_stops_before_bytes(synthetic):
    f, calls = synthetic
    with pytest.raises(adapter.InventoryRefusal, match='manual_receipt_changed'):
        stage._resolve(
            'owner',
            f.conversation,
            receipt={'speakers': {'1': {'is_user': True}}},
            deadline=time.monotonic() + 10,
            source_context=SourceResolutionContext(firestore_client=f.firestore),
        )
    assert not calls and not f.storage.downloads


def test_wrapper_marks_failed_source_invocation_unpublishable(synthetic, monkeypatch):
    f, calls = synthetic
    monkeypatch.setattr(stage, 'resolution_enabled', lambda: True)
    monkeypatch.setattr(stage.conversations_db, 'get_manual_speaker_receipt', lambda *a: {})
    monkeypatch.setattr(
        adapter, 'prepare_sources', lambda *a, **kw: (_ for _ in ()).throw(adapter.InventoryRefusal('test'))
    )
    context = SourceResolutionContext(firestore_client=f.firestore)
    stage.resolve_speakers_for_processing('owner', f.conversation, source_context=context)
    assert not context.publish_allowed and not calls


@pytest.mark.parametrize('failure', ['source_read', 'manual_race'])
def test_source_failure_requires_processing_retry_not_false_ownership(synthetic, monkeypatch, failure):
    from utils.conversations.speaker_source_context import SourceResolutionRefused

    f, calls = synthetic
    monkeypatch.setattr(stage, 'resolution_enabled', lambda: True)
    receipt = {'speakers': {'1': {'is_user': True}}} if failure == 'manual_race' else {}
    monkeypatch.setattr(stage.conversations_db, 'get_manual_speaker_receipt', lambda *a: receipt)
    if failure == 'source_read':

        def unavailable(*args, **kwargs):
            raise TimeoutError('synthetic source metadata unavailable')

        monkeypatch.setattr(adapter, 'prepare_sources', unavailable)
    # Manual-race case uses the real adapter, whose captured owner has no receipt.
    context = SourceResolutionContext(firestore_client=f.firestore)
    stage.resolve_speakers_for_processing('owner', f.conversation, source_context=context)
    assert not context.publish_allowed
    with pytest.raises(SourceResolutionRefused, match='^speaker_source_resolution_refused$'):
        context.require_publish_allowed()
    assert not calls and not f.storage.downloads


def test_authority_never_substitutes_the_wrong_sole_store(monkeypatch):
    from tests.unit.test_speaker_source_reader import Fixture, T
    from utils.conversations.speaker_source_integration import authorize_placements
    from utils.conversations.audio_placement import AudioPlacement
    from models.transcript_segment import TranscriptSegment

    f = Fixture(store='batch')
    segment = TranscriptSegment(
        id='s', text='test', speaker='SPEAKER_1', is_user=False, speaker_id_scope='sync:p', start=0, end=1
    )
    placement = {'s': AudioPlacement((T, T + 1), 'sync')}
    assert authorize_placements(f.inv, placement, [segment]) == {}
    segment.speaker_id_scope = 'final:batch:p'
    assert authorize_placements(f.inv, placement, [segment]) == {}


def test_reader_headroom_stops_before_revoking_earlier_evidence(synthetic):
    from utils.conversations.speaker_source_integration import authorize_placements, make_reader
    from utils.conversations.audio_placement import AudioPlacement

    f, _ = synthetic
    sources = f.prepare()
    segments = f.conversation.transcript_segments
    authorities = authorize_placements(
        sources.inventory, {'s': AudioPlacement((STAMP + 1, STAMP + 4), 'sync')}, segments
    )
    reader = make_reader(sources, deadline=time.monotonic() + 10, authorities=authorities)
    assert reader.ready(segments[0])
    reader(segments[0])
    sources.inventory.budget.documents = sources.inventory.budget.limits.documents - 4
    assert not reader.ready(segments[0])
    sources.inventory.revalidate(boundary='before-grouping')
    sources.inventory.revalidate(boundary='before-projection')
    reader.close()


def test_long_clip_keeps_full_window_authority_requirement():
    from dataclasses import replace
    from tests.unit.test_speaker_source_reader import Fixture, T
    from utils.conversations.speaker_source_integration import authorize_placements
    from utils.conversations.audio_placement import AudioPlacement
    from models.transcript_segment import TranscriptSegment

    f = Fixture(spans=((0, 40),))
    segment = TranscriptSegment(
        id='s', text='test', is_user=False, speaker='SPEAKER_1', speaker_id_scope='sync:p', start=0, end=40
    )
    placement = {'s': AudioPlacement((T, T + 40), 'sync')}
    authority = authorize_placements(f.inv, placement, [segment])['s']
    assert authority.window == (T + 12.5, T + 27.5)
    # A synthetic restricted route whose middle is authorized must not make
    # the original, broader placement appear authorized through clip trimming.
    f.inv.routes = tuple(replace(route, intervals=((T + 10, T + 30),)) for route in f.inv.routes)
    assert authorize_placements(f.inv, placement, [segment]) == {}


def test_existing_queued_final_pass_cannot_bypass_source_adapter(synthetic, monkeypatch):
    from utils.conversations import final_pass_retry, final_pass_batch

    f, calls = synthetic
    row = f.conversation.model_dump()
    row.update(status='completed', _recovery_transcript_decoded=True)
    monkeypatch.setattr(stage.conversations_db, 'get_conversation', lambda *a, **kw: row)
    monkeypatch.setattr(
        final_pass_batch, 'run_batch_final_pass', lambda *a, **kw: pytest.fail('unfenced queued source pass')
    )
    assert final_pass_retry.run_only('owner', f.conversation.id, 'unused') == {'outcome': 'failed_revoked'}
    assert not calls and not f.storage.downloads


def test_processing_wrapper_carries_server_context_without_retry_claim(synthetic, monkeypatch):
    from utils.conversations import processing_speakers

    f, _ = synthetic
    context = SourceResolutionContext(firestore_client=f.firestore)
    seen = []
    monkeypatch.setattr(
        stage,
        'resolve_speakers_for_processing',
        lambda uid, conversation, **kw: seen.append(kw['source_context']) or True,
    )
    assert processing_speakers.resolve_speakers_for_processing(
        'owner', f.conversation, on_persist=lambda *a: pytest.fail('legacy retry'), source_context=context
    )
    assert seen == [context]


def test_lifecycle_wrapper_forwards_server_fence(synthetic, monkeypatch):

    f, _ = synthetic
    marker = object()
    seen = []
    monkeypatch.setattr(
        lifecycle.conversations_db,
        'persist_processing_result_with_lifecycle',
        lambda uid, payload, **kw: seen.append(kw['source_fence']) or True,
    )
    payload = f.conversation.model_dump()
    payload['status'] = 'completed'
    assert lifecycle.persist_processed_conversation('owner', payload, source_fence=marker)
    assert seen == [marker]


@pytest.mark.parametrize('cold_opt_in', [False, True])
def test_source_helper_cache_is_disabled_independent_of_cold_policy(synthetic, monkeypatch, cold_opt_in):
    f, _ = synthetic
    monkeypatch.delenv('CONVERSATION_SPEAKER_COLD_START_TIMEOUT_SECONDS', raising=False)
    monkeypatch.delenv('CONVERSATION_SPEAKER_RESOLUTION_BUDGET_SECONDS', raising=False)
    if cold_opt_in:
        monkeypatch.setenv('CONVERSATION_SPEAKER_COLD_START_TIMEOUT_SECONDS', '90')
        monkeypatch.setenv('CONVERSATION_SPEAKER_RESOLUTION_BUDGET_SECONDS', '120')
    observed = []

    def embed(*args, **kwargs):
        observed.append(kwargs)
        assert kwargs.get('use_cache') is False
        return np.eye(1, 64, dtype=np.float32)

    monkeypatch.setattr(stage, 'extract_embedding_from_bytes', embed)
    stage._resolve(
        'owner',
        f.conversation,
        receipt={},
        deadline=time.monotonic() + 10,
        source_context=SourceResolutionContext(firestore_client=f.firestore),
        allow_owner_audio_repair=False,
    )
    assert len(observed) == 1


# Diagnostic-only readiness controls; reuse the existing synthetic fixture.
def diagnostic_reader(synthetic, monkeypatch, reason=None):
    f, calls = synthetic
    sources = f.prepare()
    segments = f.conversation.transcript_segments
    authorities = integration.authorize_placements(
        sources.inventory, {'s': AudioPlacement((STAMP + 1, STAMP + 4), 'sync')}, segments
    )
    original_limits = source_reader.ReaderLimits
    if reason in {'downloads', 'encoded_bytes', 'decoded_pcm'}:
        field = {'downloads': 'download_attempts', 'encoded_bytes': 'encoded_bytes', 'decoded_pcm': 'pcm_bytes'}[reason]
        monkeypatch.setattr(source_reader, 'ReaderLimits', lambda **kw: replace(original_limits(**kw), **{field: 1}))
    pools = []
    original_pool = audio_chunks.AudioChunkReadSession

    def pool(*args, **kwargs):
        value = original_pool(*args, **kwargs)
        pools.append(value)
        return value

    monkeypatch.setattr(audio_chunks, 'AudioChunkReadSession', pool)
    reader = integration.make_reader(
        sources, deadline=time.monotonic() + (0.1 if reason == 'deadline' else 30), authorities=authorities
    )
    if reason == 'documents':
        sources.inventory.budget.documents = sources.inventory.budget.limits.documents - 1
    elif reason == 'downloads':
        reader(segments[0])  # One existing allowed download; the next preflight is denied.
    elif reason == 'shared_pcm':
        pools[0].max_pcm_bytes = 1
    return f, calls, sources, reader, segments[0]


@pytest.mark.parametrize('reason', ['documents', 'deadline', 'downloads', 'encoded_bytes', 'decoded_pcm', 'shared_pcm'])
def test_closed_stop_reason_and_local_counters(synthetic, monkeypatch, caplog, reason):
    f, calls, sources, reader, segment = diagnostic_reader(synthetic, monkeypatch, reason)
    before = (len(f.firestore.calls), len(f.storage.downloads), len(calls), sources.inventory.budget.documents)
    try:
        with caplog.at_level(logging.INFO, logger=integration.__name__):
            assert not reader.ready(segment)
            assert not reader.ready(segment)
        events = [r.getMessage() for r in caplog.records if 'event=speaker_source_budget_stop ' in r.getMessage()]
        assert len(events) == 1
        event = events[0]
        assert f'reason={reason} ' in event
        assert 'phase=before_clip' in event and 'documents_limit=256' in event
        assert f'documents_used={sources.inventory.budget.documents} ' in event
        assert f'documents_reserved={len(sources.snapshots) * 10} ' in event
        assert f'encoded_reserved={len(f.storage.encoded)} ' in event
        assert 'decoded_pcm_reserved=320000 ' in event
        assert 'shared_pcm_reserved=512004 ' in event
        assert all(x not in event for x in ['destination', 'owner', 'source/', 'primary', 'test contents', 'http'])
        assert before == (
            len(f.firestore.calls),
            len(f.storage.downloads),
            len(calls),
            sources.inventory.budget.documents,
        )
    finally:
        reader.close()


def test_allowed_readiness_is_silent_and_adds_no_io(synthetic, monkeypatch, caplog):
    f, calls, sources, reader, segment = diagnostic_reader(synthetic, monkeypatch)
    before = (len(f.firestore.calls), len(f.storage.downloads), len(calls), sources.inventory.budget.documents)
    try:
        with caplog.at_level(logging.INFO, logger=integration.__name__):
            assert reader.ready(segment)
            assert reader.ready(segment)
        assert not any('speaker_source_budget_stop' in r.getMessage() for r in caplog.records)
        assert before == (
            len(f.firestore.calls),
            len(f.storage.downloads),
            len(calls),
            sources.inventory.budget.documents,
        )
    finally:
        reader.close()


def test_logging_failure_cannot_change_denial(synthetic, monkeypatch):
    f, calls, sources, reader, segment = diagnostic_reader(synthetic, monkeypatch, 'documents')

    def broken(*args, **kwargs):
        raise RuntimeError('telemetry unavailable')

    monkeypatch.setattr(integration.logger, 'info', broken)
    try:
        assert reader.ready(segment) is False
        assert reader.ready(segment) is False
    finally:
        reader.close()


def test_document_boundary_and_short_circuit(synthetic, monkeypatch):
    f, calls, sources, reader, segment = diagnostic_reader(synthetic, monkeypatch)
    budget = sources.inventory.budget
    try:
        budget.documents = budget.limits.documents - len(sources.snapshots) * 10
        assert reader.ready(segment) is True
        budget.documents += 1

        def forbidden_clock():
            raise AssertionError('deadline evaluated after a failed document predicate')

        with monkeypatch.context() as m:
            m.setattr(time, 'monotonic', forbidden_clock)
            assert reader.ready(segment) is False
    finally:
        reader.close()


def test_source_clips_never_enter_native_legacy_pacing_or_fallback(synthetic, monkeypatch):
    f, calls = synthetic
    monkeypatch.setattr(stage, 'paced_clips', lambda *a, **kw: pytest.fail('legacy pacing on source path'))
    stage._resolve(
        'owner',
        f.conversation,
        receipt={},
        deadline=time.monotonic() + 10,
        source_context=SourceResolutionContext(firestore_client=f.firestore),
    )
    assert len(calls) == 1


def test_real_locate_batch_file_clock_authorizes_real_inventory(tmp_path):
    """A real legacy file clock must not override native batch-store provenance."""
    from datetime import datetime, timezone
    from utils.other.local_storage import LocalStorageClient
    from database.audio_timeline import span_blob_metadata
    from database.audio_file_projection import finalize_audio_file_group
    from utils.other.playback_identity import resolve_sources
    from models.transcript_segment import TranscriptSegment
    from utils.conversations.audio_placement import locate, prepare_audio_coverage
    from utils.conversations.speaker_source_integration import authorize_placements
    from utils.conversations.speaker_source_inventory import (
        DocumentSnapshot,
        Limits,
        ListingPage,
        MetadataBudget,
        SpeakerSourceInventory,
    )
    from utils.conversations.v3.outline import playback_origin

    uid, rid, cid, primary = 'local-dev-user', 'synthetic-recording', 'synthetic-derived', 'synthetic-bucket'
    client = LocalStorageClient(tmp_path)
    blob = client.bucket(primary).blob(f'chunks/{uid}/{rid}/1000.000.batch.bin')
    blob.metadata = span_blob_metadata({'start': 1000.0, 'samples': 160000, 'sample_rate': 16000})
    blob.upload_from_string(b'\x00\x01' * 160000, if_generation_match=0)
    entry = audio_chunk_entry(blob, source_identity=True, primary_bucket=primary)
    original = finalize_audio_file_group(uid, rid, [entry], []).model_dump()
    alias = {**original, 'recording_id': rid, 'recording_file_id': original['id']}
    instant = lambda seconds: datetime.fromtimestamp(seconds, tz=timezone.utc)
    documents = {
        cid: {
            'id': cid,
            'uid': uid,
            'audio_files': [alias],
            'recording_pieces': [{'recording_id': rid, 'audio_file_id': original['id'], 'start': 0, 'end': 10}],
        },
        rid: {
            'id': rid,
            'uid': uid,
            'recording': True,
            'started_at': instant(1000),
            'audio_files': [original],
            'claims': [{'conversation_id': cid, 'start': instant(1000), 'end': instant(1010)}],
        },
    }
    limits = Limits(
        aliases=4, pieces=4, sources=4, documents=100, batch_size=4, listing_pages=4, page_size=4, inspected_objects=4
    )
    inventory = SpeakerSourceInventory(
        uid=uid,
        conversation_id=cid,
        budget=MetadataBudget(time.monotonic() + 10, limits, time.monotonic),
        read_documents=lambda owner, ids, deadline: {
            key: DocumentSnapshot('revision-1', documents[key]) for key in ids
        },
        list_page=lambda *args: ListingPage((entry,)),
        resolve_sources=resolve_sources,
        playback_origin=playback_origin,
        primary_bucket=primary,
        allowed_buckets=(primary,),
        enabled_stores={'batch', 'sync'},
    ).prepare()
    segment = TranscriptSegment(
        id='synthetic-segment',
        text='synthetic test',
        start=1,
        end=5,
        speaker_id=0,
        is_user=False,
        speaker_id_scope='final:batch:synthetic-unit',
        provider_speaker={'scope': 'final:batch:synthetic-unit', 'id': 0, 'timing_store': 'batch'},
    )
    mapping = {'started_at': instant(1000), 'audio_files': [alias]}
    placement = locate(
        mapping, 1, 5, segments=[segment.model_dump()], capture_spans=True, coverage=prepare_audio_coverage([alias])
    )
    assert placement.reason == 'sync' and placement.window == (1001.0, 1005.0)
    authority = authorize_placements(inventory, {segment.id: placement}, [segment])[segment.id]
    assert authority.route.store == 'batch'
    assert authority.window == (1001.0, 1005.0)
    inventory.revalidate((authority,), boundary='test-real-locate')


def batch_clock_case(**overrides):
    from tests.unit.test_speaker_source_reader import Fixture, T
    from models.transcript_segment import TranscriptSegment

    f = Fixture(store='batch')
    args = dict(
        id='s',
        text='test',
        speaker='SPEAKER_1',
        is_user=False,
        start=0,
        end=1,
        speaker_id_scope='final:batch:unit',
        provider_speaker={'scope': 'final:batch:unit', 'id': 1, 'timing_store': 'batch'},
    )
    args.update(overrides)
    return f, TranscriptSegment(**args), AudioPlacement((T, T + 1), 'sync')


@pytest.mark.parametrize('scope', ['final:batch:unit', 'final:batch:conversation:derived', None])
@pytest.mark.parametrize('store', [None, 'batch'])
def test_native_batch_store_survives_file_clock_reason(scope, store):
    f, segment, placement = batch_clock_case(speaker_id_scope=scope)
    placement = replace(placement, store=store)
    authority = integration.authorize_placements(f.inv, {'s': placement}, [segment])['s']
    assert authority.route.store == 'batch' and authority.window == placement.window


@pytest.mark.parametrize(
    'provider',
    [
        None,
        {},
        {'timing_store': None},
        {'timing_store': 'bogus'},
        {'timing_store': 1},
        {'timing_store': []},
        {'timing_store': {}},
    ],
)
def test_batch_file_clock_without_valid_timing_store_refuses(provider):
    f, segment, placement = batch_clock_case(provider_speaker=provider)
    assert integration.authorize_placements(f.inv, {'s': placement}, [segment]) == {}


@pytest.mark.parametrize(
    'conflict',
    [
        'sync_scope',
        'audio_sync',
        'placement_sync',
        'disabled_batch',
        'inventory_disabled_batch',
        'sync_timing',
        'empty_batch_scope',
    ],
)
def test_batch_clock_compatibility_preserves_conflicts(monkeypatch, conflict):
    from utils.conversations.speaker_sync_store import SPEAKER_BATCH_STORE_ENV

    f, segment, placement = batch_clock_case()
    if conflict == 'sync_scope':
        segment.speaker_id_scope = 'sync:unit'
    elif conflict == 'audio_sync':
        segment.audio_source = {'type': 'sync'}
    elif conflict == 'placement_sync':
        placement = replace(placement, store='sync')
    elif conflict == 'disabled_batch':
        monkeypatch.setenv(SPEAKER_BATCH_STORE_ENV, 'false')
    elif conflict == 'inventory_disabled_batch':
        f.inv.enabled_stores = {'sync'}
    elif conflict == 'sync_timing':
        segment.provider_speaker['timing_store'] = 'sync'
    elif conflict == 'empty_batch_scope':
        segment.speaker_id_scope = 'final:batch:'
    assert integration.authorize_placements(f.inv, {'s': placement}, [segment]) == {}


def test_true_sync_clock_still_requires_and_accepts_sync_store():
    from tests.unit.test_speaker_source_reader import Fixture, T

    _, segment, _ = batch_clock_case(speaker_id_scope='sync:unit', provider_speaker=None)
    f = Fixture(store='sync')
    placement = AudioPlacement((T, T + 1), 'sync')
    authority = integration.authorize_placements(f.inv, {'s': placement}, [segment])['s']
    assert authority.route.store == 'sync'


@pytest.mark.parametrize('failure', ['window', 'coverage', 'owner', 'version', 'deadline', 'documents', 'authorities'])
def test_batch_clock_keeps_real_inventory_and_budget_checks(failure):
    from utils.conversations.speaker_source_inventory import DocumentSnapshot, InventoryRefusal
    from tests.unit.test_speaker_source_reader import T

    f, segment, placement = batch_clock_case()
    if failure == 'window':
        placement = replace(placement, window=(T - 1, T + 1))
    elif failure == 'coverage':
        # Metadata route alone cannot authorize PCM gaps.
        route = f.inv.routes[0]
        chunk = json.loads(route.objects[0].metadata_json)
        chunk['span']['samples'] = 1
        obj = replace(route.objects[0], metadata_json=json.dumps(chunk))
        f.inv.routes = (replace(route, objects=(obj,)),)
    elif failure == 'deadline':
        f.now = 31
    elif failure == 'documents':
        f.metadata.documents = f.metadata.limits.documents
    elif failure == 'authorities':
        f.metadata.limits = replace(f.metadata.limits, authorities=1)
        f.inv.authorize_window('existing', placement.window, store='batch')
    else:
        authority = integration.authorize_placements(f.inv, {'s': placement}, [segment])['s']
        if failure == 'owner':
            f.docs['owner']['deleted'] = True
        else:
            original_read = f.inv._read_documents
            f.inv._read_documents = lambda *a: {
                k: DocumentSnapshot('v2', v.document) for k, v in original_read(*a).items()
            }
        with pytest.raises(InventoryRefusal):
            f.inv.revalidate((authority,), boundary='before-provider')
        assert integration.authorize_placements(f.inv, {'s': placement}, [segment]) == {}
        return
    if failure == 'deadline':
        with pytest.raises(InventoryRefusal):
            integration.authorize_placements(f.inv, {'s': placement}, [segment])
    elif failure == 'documents':
        authority = integration.authorize_placements(f.inv, {'s': placement}, [segment])['s']
        with pytest.raises(InventoryRefusal):
            f.inv.revalidate((authority,), boundary='before-provider')
    else:
        assert integration.authorize_placements(f.inv, {'s': placement}, [segment]) == {}
