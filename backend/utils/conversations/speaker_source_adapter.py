"""Bounded Firestore and GCS adapters for one speaker-source invocation."""

from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Callable, Mapping

from utils.conversations.speaker_source_inventory import (
    DocumentSnapshot,
    InventoryRefusal,
    Limits,
    ListingPage,
    MetadataBudget,
    SourceObjectKey,
    SpeakerSourceInventory,
)

_LIMITS = Limits(
    aliases=256,
    pieces=1500,
    sources=8,
    documents=256,
    batch_size=8,
    listing_pages=32,
    page_size=512,
    inspected_objects=4096,
)
_OWNER_FIELDS = ('audio_files', 'audio_timeline', 'recording_pieces', 'started_at')
_TRANSCRIPT_FIELDS = (
    'id',
    'text',
    'start',
    'end',
    'speaker_id_scope',
    'stt_provider',
    'speaker_word_seconds',
    'provider_speaker',
    'audio_alignment',
    'audio_capture_run',
    'audio_capture_start',
    'audio_capture_end',
    'audio_source',
)
_METADATA_FIELDS = (
    'id',
    'uid',
    'deleted',
    'is_locked',
    'recording',
    'audio_files',
    'recording_pieces',
    'audio_timeline',
    'started_at',
    'deleted_spans',
    'claims',
)


@dataclass(frozen=True)
class PreparedSources:
    inventory: SpeakerSourceInventory
    snapshots: Mapping[str, Any]
    firestore_client: Any
    fetch_encoded: Callable[[SourceObjectKey, int, float], bytes]
    transcript_parts: Mapping[str, Any] = field(default_factory=dict)


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if not math.isfinite(remaining) or remaining <= 0:
        raise InventoryRefusal('deadline')
    return remaining


def _path_part(value):
    if not isinstance(value, str) or not value or '/' in value or value in ('.', '..'):
        raise InventoryRefusal('invalid_document_path')
    return value


def _revision(snapshot):
    update_time = getattr(snapshot, 'update_time', None)
    if not isinstance(update_time, datetime) or update_time.tzinfo is None:
        raise InventoryRefusal('missing_revision')
    # Firestore returns DatetimeWithNanoseconds. A plain ISO conversion can
    # collapse distinct revisions; preserve nanos without a float timestamp.
    rfc3339 = getattr(update_time, 'rfc3339', None)
    return rfc3339() if callable(rfc3339) else update_time.astimezone(timezone.utc).isoformat()


def _matches_owner(uid, conversation, document, *, multipart_client=None, deadline=None):
    from database.conversations import decode_transcript_segments_verified
    from models.conversation import Conversation

    if not isinstance(document.get('audio_files'), list) or len(document['audio_files']) > _LIMITS.aliases:
        raise InventoryRefusal('budget_aliases_or_pieces')
    if not isinstance(document.get('recording_pieces'), list) or len(document['recording_pieces']) > _LIMITS.pieces:
        raise InventoryRefusal('budget_aliases_or_pieces')
    raw = document.get('transcript_segments')
    if isinstance(raw, dict):
        from database import transcript_multipart

        # Only native content-addressed parts; lake/blob pointers remain refused.
        if not transcript_multipart.is_multipart(raw) or multipart_client is None:
            raise InventoryRefusal('unsupported_transcript_pointer')
        manifest = transcript_multipart.Manifest.parse(raw)
        if manifest.conversation_id != conversation.id:
            raise InventoryRefusal('wrong_document')
        with transcript_multipart.use_read_deadline(transcript_multipart.ReadDeadline.start(_remaining(deadline))):
            raw = [segment for batch in manifest.decode(uid, firestore_client=multipart_client) for segment in batch]
        # Native parts have already been decoded; preserve grouping verification.
    segments = decode_transcript_segments_verified(uid, raw, bool(document.get('transcript_segments_compressed')))
    if not segments:
        raise InventoryRefusal('missing_transcript')
    # Use the same validation/defaults as the in-memory input, without loading
    # unrelated card, profile, search, or display state as part of this bind.
    captured = Conversation.model_validate(
        {
            **{field: document.get(field) for field in _OWNER_FIELDS},
            'id': conversation.id,
            'created_at': document.get('created_at'),
            'finished_at': document.get('finished_at'),
            'structured': {},
            'transcript_segments': segments,
        }
    )
    if any(getattr(captured, field) != getattr(conversation, field) for field in _OWNER_FIELDS):
        raise InventoryRefusal('owner_input_changed')

    # The caller may already have overlaid manual labels. Bind the ordered
    # transcript and audio/provider clocks, not mutable identity projections.
    def transcript_input(segment):
        return tuple(getattr(segment, field) for field in _TRANSCRIPT_FIELDS)

    if [transcript_input(s) for s in captured.transcript_segments] != [
        transcript_input(s) for s in conversation.transcript_segments
    ]:
        raise InventoryRefusal('owner_input_changed')


class _SourceAdapter:
    def __init__(self, uid, conversation, firestore_client, budget, storage, buckets):
        self.uid = _path_part(uid)
        self.conversation = conversation
        self.conversation_id = _path_part(conversation.id)
        self.firestore = firestore_client
        self.budget = budget
        self.storage = storage
        self.buckets = buckets
        self.snapshots = {}
        self.transcript_parts = {}
        self._listing_cursors = {}
        self._seen_pages = set()

    def collection(self, name):
        # Native Manifest.load_parts constructs refs on the same effective client.
        return self.firestore.collection(name)

    def get_all(self, references, **options):
        """Native multipart RPC seam: shared metadata budget, bounded batches, no retry."""
        prefix = f'users/{self.uid}/conversations/{self.conversation_id}/transcript_parts/'
        paths = {ref.path for ref in references}
        if len(paths) != len(references) or any(
            not path.startswith(prefix) or '/' in path[len(prefix) :] for path in paths
        ):
            raise InventoryRefusal('wrong_document')
        self.budget.charge('documents', len(references))
        deadline = min(self.budget.deadline, time.monotonic() + options['timeout'])
        seen = set()
        for start in range(0, len(references), self.budget.limits.batch_size):
            batch = references[start : start + self.budget.limits.batch_size]
            batch_paths = {ref.path for ref in batch}
            for snap in self.firestore.get_all(batch, retry=None, timeout=_remaining(deadline)):
                self.budget.check()
                path = snap.reference.path
                if path not in batch_paths or path in seen or snap.id != path.rsplit('/', 1)[-1] or not snap.exists:
                    raise InventoryRefusal('unavailable_transcript_part')
                _revision(snap)
                seen.add(path)
                self.transcript_parts[snap.id] = snap
                yield snap
        if seen != paths:
            raise InventoryRefusal('unavailable_transcript_part')

    def read_documents(self, uid, ids, deadline):
        if uid != self.uid:
            raise InventoryRefusal('wrong_owner')
        by_path = {f'users/{uid}/conversations/{_path_part(cid)}': cid for cid in ids}
        references = [self.firestore.document(path) for path in by_path]
        result = {}
        for snapshot in self.firestore.get_all(references, timeout=_remaining(deadline), retry=None):
            _remaining(deadline)
            cid = by_path.get(snapshot.reference.path)
            if cid is None or cid in result or cid != snapshot.id:
                raise InventoryRefusal('wrong_document')
            revision = _revision(snapshot)
            document = snapshot.to_dict()
            if not snapshot.exists or not isinstance(document, dict):
                raise InventoryRefusal('unavailable_document')
            if document.get('id', cid) != cid or document.get('uid', uid) != uid:
                raise InventoryRefusal('wrong_document')
            if cid not in self.snapshots:
                if cid == self.conversation_id:
                    if document.get('deleted') or document.get('is_locked'):
                        raise InventoryRefusal('unavailable_document')
                    _matches_owner(uid, self.conversation, document, multipart_client=self, deadline=deadline)
                self.snapshots[cid] = snapshot
            # Exact revisions bind every field, but the core consumes only
            # source metadata. Do not hash unrelated bytes or decrypt sources.
            metadata = {field: document[field] for field in _METADATA_FIELDS if field in document}
            metadata.setdefault('id', cid)
            result[cid] = DocumentSnapshot(revision, metadata)
        return result

    def _prefix(self, uid, recording_id):
        if uid != self.uid:
            raise InventoryRefusal('wrong_owner')
        return f'chunks/{uid}/{_path_part(recording_id)}/'

    @staticmethod
    def _check_path(path, prefix):
        if not isinstance(path, str) or not path.startswith(prefix):
            raise InventoryRefusal('wrong_object_path')
        _path_part(path[len(prefix) :])

    def list_page(self, uid, recording_id, cursor, page_size, deadline):
        from database.audio_chunk_metadata import audio_chunk_entry
        from utils.other.raw_audio_read import finish_audio_listing

        prefix = self._prefix(uid, recording_id)
        bucket_index, page_token = (0, None) if cursor is None else self._listing_cursors.pop(cursor)
        request_key = (recording_id, bucket_index, page_token)
        if request_key in self._seen_pages:
            raise InventoryRefusal('listing_cursor_cycle')
        self._seen_pages.add(request_key)
        bucket_name = self.buckets[bucket_index]
        _remaining(deadline)
        client = self.storage._get_storage_client()
        bucket = client.bucket(bucket_name)
        # Use one fresh iterator per page so each request gets a fresh remaining
        # deadline, and never let the SDK implicitly advance to the next page.
        # Request at most the remaining allowance; a further page is refused.
        allowance = min(page_size, self.budget.limits.inspected_objects - self.budget.inspected_objects)
        if allowance <= 0:
            raise InventoryRefusal('budget_inspected_objects')
        iterator = bucket.list_blobs(
            prefix=prefix, page_size=allowance, page_token=page_token, timeout=_remaining(deadline), retry=None
        )
        page = next(iterator.pages, ())
        chunks = []
        skipped = 0
        for count, blob in enumerate(page, start=1):
            _remaining(deadline)
            if count > allowance:
                raise InventoryRefusal('budget_inspected_objects')
            self._check_path(blob.name, prefix)
            if blob.bucket.name != bucket_name:
                raise InventoryRefusal('wrong_object_bucket')
            entry = audio_chunk_entry(blob, source_identity=True, primary_bucket=self.buckets[0])
            if entry is None:
                skipped += 1
                continue
            if isinstance(blob.metadata, dict) and 'framed_receipt' in blob.metadata:
                # Preserve the canonical manifest fields, but never treat a
                # framed projection as independently authorized encoded PCM.
                entry['projection'] = True
            chunks.append(entry)
        # The core charges returned entries. Skipped but inspected objects
        # spend the same budget; an unrelated suffix cannot make listing free.
        self.budget.charge('inspected_objects', skipped)
        chunks = tuple(finish_audio_listing(chunks, [], True))
        next_token = iterator.next_page_token
        if next_token is None and bucket_index + 1 < len(self.buckets):
            bucket_index += 1
        elif next_token is None:
            return ListingPage(chunks)
        next_cursor = str(len(self._seen_pages))
        self._listing_cursors[next_cursor] = (bucket_index, next_token)
        return ListingPage(chunks, next_cursor)

    def fetch_encoded(self, key, maximum_bytes, absolute_deadline):
        prefix = self._prefix(key.uid, key.recording_id)
        self._check_path(key.path, prefix)
        if key.bucket not in self.buckets or type(key.generation) is not int or key.generation <= 0:
            raise InventoryRefusal('invalid_object_identity')
        size = json.loads(key.metadata_json).get('size')
        if type(size) is not int or type(maximum_bytes) is not int or not 0 < size <= maximum_bytes:
            raise InventoryRefusal('encoded_size_limit')
        deadline = min(absolute_deadline, self.budget.deadline)
        semaphore = self.storage.get_storage_chunk_semaphore()
        if not semaphore.acquire(timeout=_remaining(deadline)):
            raise InventoryRefusal('deadline')
        try:
            blob = self.storage._get_storage_client().bucket(key.bucket).blob(key.path, generation=key.generation)
            encoded = blob.download_as_bytes(
                start=0,
                end=size - 1,
                raw_download=True,
                if_generation_match=key.generation,
                retry=None,
                timeout=_remaining(deadline),
            )
            _remaining(deadline)
        finally:
            semaphore.release()
        if not isinstance(encoded, bytes) or len(encoded) != size:
            raise InventoryRefusal('encoded_size_changed')
        return encoded


def prepare_sources(uid, conversation, *, firestore_client, deadline) -> PreparedSources:
    """Capture current SDK snapshots and prepare the inventory without reading audio."""
    from config.refactor_modes import default_on
    from utils.conversations.speaker_sync_store import SPEAKER_BATCH_STORE_ENV, SPEAKER_SYNC_STORE_ENV, in_store
    from utils.conversations.v3.outline import playback_origin
    from utils.other import storage
    from utils.other.playback_identity import resolve_sources

    _remaining(deadline)
    primary = storage.private_cloud_sync_bucket
    buckets = tuple(dict.fromkeys(name for name in (primary, os.getenv('BUCKET_AUDIO_DERIVED', '').strip()) if name))
    budget = MetadataBudget(deadline=deadline, limits=_LIMITS, clock=time.monotonic)
    adapter = _SourceAdapter(uid, conversation, firestore_client, budget, storage, buckets)

    def resolve_encoded_sources(audio_file, chunks):
        selected = resolve_sources(audio_file, sorted(chunks, key=lambda chunk: chunk['timestamp']))
        for chunk in selected:
            store = 'batch' if chunk['is_batch'] else 'sync'
            if not in_store(chunk, store):
                raise InventoryRefusal('unsupported_encoded_store')
        return selected

    inventory = SpeakerSourceInventory(
        uid=uid,
        conversation_id=conversation.id,
        budget=budget,
        read_documents=adapter.read_documents,
        list_page=adapter.list_page,
        resolve_sources=resolve_encoded_sources,
        playback_origin=playback_origin,
        primary_bucket=primary,
        allowed_buckets=buckets,
        enabled_stores={
            name
            for name, flag in (('sync', SPEAKER_SYNC_STORE_ENV), ('batch', SPEAKER_BATCH_STORE_ENV))
            if default_on(flag)
        },
    ).prepare()
    keys = frozenset(key for route in inventory.routes for key in route.objects)

    def fetch_encoded(key, maximum_bytes, absolute_deadline):
        if not inventory.snapshot_digest or key not in keys:
            raise InventoryRefusal('unbound_object')
        return adapter.fetch_encoded(key, maximum_bytes, absolute_deadline)

    return PreparedSources(
        inventory=inventory,
        snapshots=MappingProxyType(dict(adapter.snapshots)),
        firestore_client=firestore_client,
        fetch_encoded=fetch_encoded,
        transcript_parts=MappingProxyType(dict(adapter.transcript_parts)),
    )
