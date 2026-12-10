"""Source-authoritative lab seeding; local storage is an explicitly declared peer.

Use native PCM batch upload, metadata parser and AudioFile projection. No source
inventory, source context, reader, owner/version guard or fence is replaced.
The only storage adaptation adds bounded SDK-style pages to LocalBucket.
"""
from __future__ import annotations

from contextlib import contextmanager
import io
import wave
from dataclasses import dataclass
from unittest.mock import patch

from google.api_core.exceptions import PreconditionFailed

from database.audio_chunk_metadata import audio_chunk_entry
from database.audio_file_projection import finalize_audio_file_group
from utils.other import local_storage, storage


@dataclass
class LocalPages:
    rows: list
    page_size: int
    page_token: str | None

    @property
    def pages(self):
        start = int(self.page_token or '0')
        if start < 0 or start > len(self.rows) or self.page_size <= 0:
            raise ValueError('invalid local listing page')
        end = min(start + self.page_size, len(self.rows))
        self.next_page_token = str(end) if end < len(self.rows) else None
        yield self.rows[start:end]

    def __iter__(self):
        return iter(self.rows)


def install_pages(stack):
    original = local_storage.LocalBucket.list_blobs

    def listing(bucket, prefix='', *args, **kwargs):
        rows = original(bucket, prefix, *args, **kwargs)
        if 'page_size' not in kwargs:
            return rows
        if kwargs.get('retry') is not None or kwargs.get('timeout', 0) <= 0:
            raise ValueError('unbounded local listing')
        return LocalPages(list(rows), kwargs['page_size'], kwargs.get('page_token'))

    original_open = local_storage.LocalBlob.open

    @contextmanager
    def opened(blob, mode='rb', *args, **kwargs):
        if mode != 'wb':
            with original_open(blob, mode, *args, **kwargs) as handle:
                yield handle
            return
        match = kwargs.get('if_generation_match')
        if match not in (None, 0):
            blob._check_generation(match)
        blob.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            handle = blob.path.open('xb' if match == 0 else 'wb')
        except FileExistsError as error:
            raise PreconditionFailed('local peer create-only conflict') from error
        with handle:
            yield handle
        blob.patch()  # Native LocalBlob.open omits the GCS close/metadata contract.

    stack.enter_context(patch.object(local_storage.LocalBlob, 'open', opened))
    stack.enter_context(patch.object(local_storage.LocalBucket, 'list_blobs', listing))


def seed_source_files(uid, recording_id, units):
    """Stage only this synthetic recording; immutable generations come from LocalBlob."""
    if uid != 'local-dev-user':
        raise ValueError('source fixture requires synthetic owner')
    client = storage._get_storage_client()
    if not isinstance(client, local_storage.LocalStorageClient):
        raise ValueError('source fixture requires local storage')
    chunks = []
    for unit in sorted(units, key=lambda u: u.item.capture_at):
        if unit.item.owner_id != uid or unit.receipt_conversation_id != recording_id:
            raise ValueError('source fixture ownership mismatch')
        with wave.open(io.BytesIO(unit.wav), 'rb') as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 16000):
                raise ValueError('unsupported source fixture format')
            pcm = wav.readframes(wav.getnframes())
        start = unit.item.capture_at
        paths = storage.upload_audio_chunks_batch(
            [{'data': pcm, 'timestamp': start,
              'span': {'start': start, 'samples': len(pcm) // 2, 'sample_rate': 16000}}],
            uid, recording_id, data_protection_level='standard', sample_rate=16000,
            reconcile_prefix=False,
        )
        for path in paths:
            blob = client.bucket(storage.private_cloud_sync_bucket).blob(path)
            blob.reload()
            chunks.append(audio_chunk_entry(blob, source_identity=True,
                                            primary_bucket=storage.private_cloud_sync_bucket))
    if not chunks or any(chunk is None for chunk in chunks):
        raise ValueError('missing canonical source metadata')
    projected = finalize_audio_file_group(uid, recording_id, chunks, [])
    if projected is None or not projected.source_fingerprint:
        raise ValueError('missing immutable source identity')
    return [projected.model_dump(mode='python')]
