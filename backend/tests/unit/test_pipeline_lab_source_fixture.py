"""Local source peer: real parser/projection and generation-pinned adapter reads."""

from contextlib import ExitStack
import json
import threading
import time
from types import SimpleNamespace

import pytest
from google.api_core.exceptions import PreconditionFailed

from database.audio_chunk_metadata import audio_chunk_entry
from database.audio_file_projection import finalize_audio_file_group
from database.audio_timeline import span_blob_metadata
from testing.pipeline_lab.speakers.source_fixture import LocalPages, install_pages, seed_source_files
from utils.conversations.speaker_source_adapter import _SourceAdapter
from utils.conversations.speaker_source_inventory import SourceObjectKey, InventoryRefusal
from utils.other.local_storage import LocalStorageClient
from utils.other.playback_identity import resolve_sources


def test_local_pages_are_bounded_and_resumable(tmp_path):
    client = LocalStorageClient(tmp_path)
    bucket = client.bucket('synthetic-bucket')
    for n in range(5):
        bucket.blob(f'chunks/{n}.bin').upload_from_string(b'00')
    with ExitStack() as stack:
        install_pages(stack)
        listing = bucket.list_blobs(prefix='chunks/', page_size=2, timeout=2, retry=None)
        first = list(next(listing.pages))
        assert len(first) == 2 and listing.next_page_token == '2'
        other = bucket.list_blobs(
            prefix='chunks/', page_size=2, page_token=listing.next_page_token, timeout=2, retry=None
        )
        assert len(list(next(other.pages))) == 2 and other.next_page_token == '4'
        assert {b.name for b in first}.isdisjoint(b.name for b in next(other.pages))


def test_canonical_identity_and_pinned_read_refuse_generation_or_owner_change(tmp_path):
    client = LocalStorageClient(tmp_path)
    uid, rid, primary = 'local-dev-user', 'synthetic-recording', 'synthetic-bucket'
    blob = client.bucket(primary).blob(f'chunks/{uid}/{rid}/1000.000.batch.bin')
    blob.metadata = span_blob_metadata({'start': 1000.0, 'samples': 16000, 'sample_rate': 16000})
    blob.upload_from_string(b'\x00\x01' * 16000, if_generation_match=0)
    blob.reload()
    entry = audio_chunk_entry(blob, source_identity=True, primary_bucket=primary)
    projected = finalize_audio_file_group(uid, rid, [entry], [])
    assert projected.source_fingerprint and projected.duration == 1.0
    assert resolve_sources(projected.model_dump(), [entry]) == [entry]
    peer = SimpleNamespace(
        _get_storage_client=lambda: client, get_storage_chunk_semaphore=lambda: threading.BoundedSemaphore(1)
    )
    adapter = _SourceAdapter(
        uid,
        SimpleNamespace(id='synthetic-derived'),
        None,
        SimpleNamespace(deadline=time.monotonic() + 10),
        peer,
        (primary,),
    )
    key = SourceObjectKey(uid, rid, projected.id, 'batch', primary, blob.name, blob.generation, json.dumps(entry))
    assert adapter.fetch_encoded(key, 32000, time.monotonic() + 5) == b'\x00\x01' * 16000
    forged = SourceObjectKey(
        'wrong-owner', rid, projected.id, 'batch', primary, blob.name, blob.generation, json.dumps(entry)
    )
    with pytest.raises(InventoryRefusal, match='wrong_owner'):
        adapter.fetch_encoded(forged, 32000, time.monotonic() + 5)
    blob.upload_from_string(b'\x01\x00' * 16000)
    with pytest.raises(PreconditionFailed):
        adapter.fetch_encoded(key, 32000, time.monotonic() + 5)


def test_seeder_refuses_non_synthetic_owner_without_io():
    with pytest.raises(ValueError, match='synthetic owner'):
        seed_source_files('wrong-owner', 'synthetic-recording', [])


def test_stream_upload_persists_native_span_and_create_only(tmp_path):
    client = LocalStorageClient(tmp_path)
    bucket = client.bucket('synthetic-bucket')
    blob = bucket.blob('chunks/local-dev-user/synthetic-recording/1000.000.batch.bin')
    blob.metadata = span_blob_metadata({'start': 1000.0, 'samples': 2, 'sample_rate': 16000})
    with ExitStack() as stack:
        install_pages(stack)
        with blob.open('wb', if_generation_match=0) as handle:
            handle.write(b'\x00\x01' * 2)
        listed = list(bucket.list_blobs(prefix='chunks/'))[0]
        parsed = audio_chunk_entry(listed, source_identity=True, primary_bucket=bucket.name)
        assert parsed['span'] == {'start': 1000.0, 'samples': 2, 'sample_rate': 16000}
        assert listed.download_as_bytes(if_generation_match=parsed['generation']) == b'\x00\x01' * 2
        with pytest.raises(PreconditionFailed):
            with blob.open('wb', if_generation_match=0):
                pytest.fail('must not open a committed generation')


def test_source_path_report_requires_every_real_observation_and_no_legacy_pass():
    from testing.pipeline_lab.speakers.scenario import verified_source_path

    counts = {'source_prepare_success': 1, 'source_authorized_clips_read': 1, 'source_publication_fence_validated': 1}
    assert verified_source_path(counts, [])
    for key in counts:
        assert not verified_source_path({**counts, key: 0}, [])
    assert not verified_source_path(counts, ['success'])


def test_product_batch_legacy_clock_sync_reason_conflicts_with_actual_batch_store(tmp_path):
    """Native batch-store provenance survives the legacy file-clock reason."""
    from datetime import datetime, timezone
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
    # Both real inventory and bridge must authorize the same batch window.
    assert inventory.authorize_window(segment.id, placement.window, store='batch').route.store == 'batch'
    authority = authorize_placements(inventory, {segment.id: placement}, [segment])[segment.id]
    assert authority.route.store == 'batch'
    assert authority.window == placement.window
