"""Invocation-local, server-only source authority for atomic speaker writes.

Never reconstruct receipts from model dictionaries or persisted fields. Adapters
freeze the raw Firestore versions used for metadata reads, before decoding audio.
All guarded callbacks read through the writer's client, before staging anything.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import math
import threading
import time
from typing import Any, Callable, Iterable


class SpeakerSourceFenceRefused(ValueError):
    """A bounded reason only; do not expose customer document paths."""


def _require(condition, reason):
    if not condition:
        raise SpeakerSourceFenceRefused(reason)


def _id(value):
    return isinstance(value, str) and bool(value) and '/' not in value


def snapshot_revision(update_time):
    """Lossless SDK revision, matching the trusted metadata adapter.

    DatetimeWithNanoseconds inherits datetime equality and __str__, both of
    which can drop sub-microsecond precision. Its rfc3339 method preserves it.
    Plain datetimes retain the existing string representation in synthetic and
    legacy adapters. Missing snapshots have no update-time revision.
    """
    if update_time is None:
        return None
    if isinstance(update_time, str):
        return update_time
    rfc3339 = getattr(update_time, 'rfc3339', None)
    return rfc3339() if callable(rfc3339) else str(update_time)


def _database_identity(client):
    # Firestore's fully qualified database string includes the effective project
    # and database (including non-default databases), not credential provenance.
    project = getattr(client, 'project', None)
    database = getattr(client, '_database_string', None)
    if project is None and database is None:
        return None  # Strict synthetic fakes: caller must use the exact bound object.
    _require(
        isinstance(project, str) and bool(project) and isinstance(database, str) and bool(database),
        'invalid_source_database',
    )
    return project, database


@dataclass(frozen=True)
class DocumentVersion:
    conversation_id: str
    exists: bool
    update_time: Any

    def __post_init__(self):
        _require(_id(self.conversation_id), 'invalid_document')
        _require(type(self.exists) is bool, 'invalid_existence')
        # Preserve Firestore's nanosecond timestamp; datetime conversion loses CAS precision.
        valid_stamp = isinstance(self.update_time, datetime) or (
            isinstance(self.update_time, str) and bool(self.update_time)
        )
        _require(valid_stamp if self.exists else self.update_time is None, 'invalid_version')
        object.__setattr__(self, 'update_time', snapshot_revision(self.update_time))


@dataclass(frozen=True)
class TranscriptPartVersion:
    part_id: str
    update_time: Any

    def __post_init__(self):
        _require(
            isinstance(self.part_id, str)
            and len(self.part_id) == 64
            and all(c in '0123456789abcdef' for c in self.part_id),
            'invalid_transcript_part',
        )
        version = DocumentVersion(self.part_id, True, self.update_time)
        object.__setattr__(self, 'update_time', version.update_time)


@dataclass
class _Budget:
    attempts: int = 0
    document_reads: int = 0
    transaction_deadline: float | None = None
    lock: Any = field(default_factory=threading.RLock, repr=False)


@dataclass(frozen=True)
class SpeakerSourceReceipt:
    uid: str
    conversation_id: str
    versions: tuple[DocumentVersion, ...]
    deadline: float | None = None
    max_attempts: int = 5
    max_document_reads: int = 128
    clock: Callable[[], float] = field(default=time.monotonic, repr=False, compare=False)
    transaction_timeout: float = 10.0
    firestore_client: Any = field(default=None, repr=False, compare=False)
    transcript_parts: tuple[TranscriptPartVersion, ...] = ()
    database_identity: tuple[str, str] | None = field(default=None, init=False, repr=False)
    _budget: _Budget = field(default_factory=_Budget, init=False, repr=False, compare=False)

    def __post_init__(self):
        _require(_id(self.uid) and _id(self.conversation_id), 'invalid_owner')
        if self.firestore_client is not None:
            collection = getattr(self.firestore_client, 'collection', None)
            if callable(collection):
                parent = collection('users').document(self.uid).collection('conversations')
                resolved_client = getattr(parent, '_client', self.firestore_client)
            else:
                # Metadata-only strict fakes have no ref navigation; they retain
                # exact-object binding and cannot be used by a real writer.
                resolved_client = self.firestore_client
            object.__setattr__(self, 'database_identity', _database_identity(resolved_client))
        _require(type(self.versions) is tuple and bool(self.versions), 'invalid_versions')
        _require(all(type(v) is DocumentVersion for v in self.versions), 'invalid_versions')
        ids = [v.conversation_id for v in self.versions]
        _require(len(ids) == len(set(ids)) and self.conversation_id in ids, 'invalid_versions')
        _require(next(v.exists for v in self.versions if v.conversation_id == self.conversation_id), 'missing_owner')
        _require(
            type(self.transcript_parts) is tuple
            and all(type(p) is TranscriptPartVersion for p in self.transcript_parts),
            'invalid_transcript_parts',
        )
        _require(
            len({p.part_id for p in self.transcript_parts}) == len(self.transcript_parts), 'invalid_transcript_parts'
        )
        _require(type(self.max_attempts) is int and 0 < self.max_attempts <= 20, 'invalid_attempt_limit')
        _require(
            type(self.max_document_reads) is int
            and len(ids) + len(self.transcript_parts) <= self.max_document_reads <= 1000,
            'invalid_document_limit',
        )
        _require(
            type(self.transaction_timeout) in (int, float)
            and math.isfinite(self.transaction_timeout)
            and 0 < self.transaction_timeout <= 60,
            'invalid_transaction_timeout',
        )
        if self.deadline is not None:
            _require(type(self.deadline) in (int, float) and math.isfinite(self.deadline), 'invalid_deadline')
            _require(self.clock() < self.deadline, 'source_deadline')

    def remaining(self):
        with self._budget.lock:
            now = self.clock()
            if self._budget.transaction_deadline is None:
                self._budget.transaction_deadline = now + self.transaction_timeout
            deadline = self._budget.transaction_deadline
            if self.deadline is not None:
                deadline = min(deadline, self.deadline)
            remaining = deadline - now
            _require(math.isfinite(remaining) and remaining > 0, 'source_deadline')
            return remaining

    def _charge(self):
        with self._budget.lock:
            self.remaining()
            _require(self._budget.attempts < self.max_attempts, 'source_replay_budget')
            _require(
                self._budget.document_reads + len(self.versions) + len(self.transcript_parts)
                <= self.max_document_reads,
                'source_document_budget',
            )
            # Charge attempts even when transport errors or CAS refusals abort this callback.
            self._budget.attempts += 1
            self._budget.document_reads += len(self.versions) + len(self.transcript_parts)


def freeze_receipt(
    *,
    uid: str,
    conversation_id: str,
    versions: Iterable[DocumentVersion],
    deadline: float | None = None,
    max_attempts: int = 5,
    max_document_reads: int = 128,
    clock: Callable[[], float] = time.monotonic,
    transaction_timeout: float = 10.0,
    firestore_client: Any = None,
    transcript_parts: Iterable[TranscriptPartVersion] = (),
) -> SpeakerSourceReceipt:
    """Called ONLY by trusted metadata adapter with raw snapshot versions.

    Include owner and every source/alias document inspected, including absences.
    update_time may be the raw SDK timestamp or its lossless rfc3339() revision.
    Use snapshot_revision(snapshot.update_time) for a uniform adapter helper.
    Missing documents use exists=False, update_time=None (not the string 'None').
    transaction_timeout starts at the first guarded callback, not during metadata,
    embedding or summary work; all callback replays share that absolute deadline.
    Optional deadline adds a stricter upstream monotonic deadline when desired.
    Pass firestore_client to bind the receipt to the metadata adapter's client.
    """
    return SpeakerSourceReceipt(
        uid,
        conversation_id,
        tuple(versions),
        deadline,
        max_attempts,
        max_document_reads,
        clock,
        transaction_timeout,
        firestore_client,
        tuple(transcript_parts),
    )


def validate_in_transaction(receipt, *, transaction, client, uid, conversation_id):
    """Read frozen refs on this client. Raise before caller stages any writes.

    Reads participate in Firestore's transaction conflict detection; a concurrent
    edit after validation aborts/replays the whole callback, not just this fence.
    None preserves the legacy path; dictionaries are deliberately never accepted.
    """
    if receipt is None:
        return
    _require(type(receipt) is SpeakerSourceReceipt, 'invalid_source_receipt')
    _require(receipt.uid == uid and receipt.conversation_id == conversation_id, 'source_owner_mismatch')
    # Resolve the collection once: a lazy client proxy may select a fresh client
    # per attribute access. Validate the concrete client that owns THESE read refs.
    parent = client.collection('users').document(uid).collection('conversations')
    resolved_client = getattr(parent, '_client', client)
    if receipt.database_identity is not None:
        _require(_database_identity(resolved_client) == receipt.database_identity, 'source_database_mismatch')
    else:
        _require(receipt.firestore_client is None or receipt.firestore_client is client, 'source_client_mismatch')
    receipt._charge()
    for version in receipt.versions:
        snapshot = parent.document(version.conversation_id).get(
            transaction=transaction, retry=None, timeout=min(5.0, receipt.remaining())
        )
        receipt.remaining()
        _require(bool(snapshot.exists) == version.exists, 'source_existence_changed')
        current_stamp = snapshot_revision(getattr(snapshot, 'update_time', None))
        _require(current_stamp == version.update_time, 'source_revision_changed')
    receipt.remaining()

    # Parent manifest and every content-addressed part participate in the same
    # conflict set. Never rehydrate transcript bytes inside a writer callback.
    parts = parent.document(conversation_id).collection('transcript_parts') if receipt.transcript_parts else None
    for version in receipt.transcript_parts:
        snapshot = parts.document(version.part_id).get(
            transaction=transaction, retry=None, timeout=min(5.0, receipt.remaining())
        )
        receipt.remaining()
        _require(bool(snapshot.exists), 'transcript_part_missing')
        _require(snapshot_revision(snapshot.update_time) == version.update_time, 'transcript_part_changed')
    receipt.remaining()
