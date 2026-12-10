"""Invocation-local metadata authority. No DB, storage, PCM or provider imports.

Callers must inject the canonical playback_identity.resolve_sources and
v3.outline.playback_origin; neither playback artifact building nor main is loaded.
This is not a decoded proof or an atomic persistence fence.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from typing import Any, Callable, Mapping


class InventoryRefusal(RuntimeError):
    """Bounded non-sensitive reason, never a document/path in the error."""


def _require(condition, reason):
    if not condition:
        raise InventoryRefusal(reason)


def _number(value):
    _require(type(value) in (int, float) and math.isfinite(value), 'invalid_number')
    return float(value)


def _interval(start, end):
    a, b = _number(start), _number(end)
    _require(a < b, 'invalid_interval')
    return a, b


def _utc_seconds(value):
    # Matches outline.utc: naive stored datetimes are interpreted as UTC.
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    _require(isinstance(value, datetime), 'invalid_datetime')
    return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value).timestamp()


def _json(value):
    def encode(item):
        if isinstance(item, datetime):
            return {'utc_datetime': _utc_seconds(item)}
        raise TypeError('unsupported metadata')

    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False, default=encode)


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _union(intervals):
    result = []
    for a, b in sorted(set(intervals)):
        if result and a <= result[-1][1]:
            result[-1] = (result[-1][0], max(result[-1][1], b))
        else:
            result.append((a, b))
    return tuple(result)


def _subtract(intervals, deleted):
    for a, b in deleted:
        intervals = [(s, min(e, a)) for s, e in intervals if s < a] + [(max(s, b), e) for s, e in intervals if b < e]
    return intervals


def _deletions(document):
    spans = document.get('deleted_spans', [])
    _require(isinstance(spans, list), 'unsupported_deletions')
    return [_interval(_utc_seconds(s['start']), _utc_seconds(s['end'])) for s in spans]


@dataclass(frozen=True)
class DocumentSnapshot:
    # Opaque stable version, including tombstone/missing versions, supplied by adapter.
    revision: str
    document: Mapping[str, Any] | None


@dataclass(frozen=True)
class ListingPage:
    chunks: tuple[Mapping[str, Any], ...]
    next_cursor: str | None = None


@dataclass(frozen=True)
class Limits:
    # Required caller choices: these are not a production rollout configuration.
    aliases: int
    pieces: int
    sources: int
    documents: int
    batch_size: int
    listing_pages: int
    page_size: int
    inspected_objects: int
    authorities: int = 1500

    def __post_init__(self):
        _require(all(type(v) is int and v > 0 for v in vars(self).values()), 'invalid_limits')


@dataclass
class MetadataBudget:
    deadline: float
    limits: Limits
    clock: Callable[[], float]
    documents: int = 0
    listing_pages: int = 0
    inspected_objects: int = 0

    def check(self):
        _require(self.clock() < self.deadline, 'deadline')

    def charge(self, kind, count):
        self.check()
        value = getattr(self, kind) + count
        _require(value <= getattr(self.limits, kind), 'budget_' + kind)
        setattr(self, kind, value)


@dataclass(frozen=True)
class SourceObjectKey:
    uid: str
    recording_id: str
    original_file_id: str
    store: str
    bucket: str
    path: str
    generation: int
    # Complete original listing metadata, including spans, checksums and selectors.
    # Raw/projection objects are deliberately unsupported, not path-collapsed.
    metadata_json: str


@dataclass(frozen=True)
class SourceRoute:
    recording_id: str
    original_file_id: str
    store: str
    intervals: tuple[tuple[float, float], ...]
    objects: tuple[SourceObjectKey, ...]


@dataclass(frozen=True)
class WindowAuthority:
    segment_id: str
    window: tuple[float, float]
    route: SourceRoute
    snapshot_digest: str


class SpeakerSourceInventory:
    """Strict single-route encoded-only core, prepared once per resolution.

    read_documents(uid, ids_tuple, deadline) -> {id: DocumentSnapshot}
    list_page(uid, recording_id, cursor, page_size, deadline) -> ListingPage
    resolve_sources(file_dict, chunks_list) -> selected original chunk dicts
    playback_origin(file_dict, recording_dict) -> datetime | None

    Every callback must honor the SAME absolute deadline and avoid hidden retries.
    The adapter owns bounded I/O, authenticated ownership and trustworthy revisions.
    """

    def __init__(
        self,
        *,
        uid,
        conversation_id,
        budget,
        read_documents,
        list_page,
        resolve_sources,
        playback_origin,
        primary_bucket,
        allowed_buckets,
        enabled_stores,
    ):
        self.uid = uid
        self.conversation_id = conversation_id
        self.budget = budget
        self._read_documents = read_documents
        self._list_page = list_page
        self._resolve_sources = resolve_sources
        self._playback_origin = playback_origin
        self.primary_bucket = primary_bucket
        self.allowed_buckets = frozenset(allowed_buckets)
        _require(isinstance(primary_bucket, str) and primary_bucket in self.allowed_buckets, 'invalid_primary_bucket')
        self.enabled_stores = frozenset(enabled_stores)
        _require(bool(self.allowed_buckets) and self.enabled_stores <= {'sync', 'batch'}, 'invalid_policy')
        self.routes = ()
        self._snapshots = {}
        self._authorities = []
        self._state = 'new'
        self.snapshot_digest = ''

    def _read(self, ids):
        result = {}
        for offset in range(0, len(ids), self.budget.limits.batch_size):
            batch = ids[offset : offset + self.budget.limits.batch_size]
            self.budget.charge('documents', len(batch))  # Attempts, including failures, count.
            snapshots = self._read_documents(self.uid, batch, self.budget.deadline)
            self.budget.check()
            _require(set(snapshots) == set(batch), 'incomplete_documents')
            for cid, snapshot in snapshots.items():
                _require(
                    isinstance(snapshot, DocumentSnapshot)
                    and isinstance(snapshot.revision, str)
                    and bool(snapshot.revision),
                    'missing_revision',
                )
                doc = snapshot.document
                if doc is not None:
                    _require(isinstance(doc, Mapping) and doc.get('id') == cid, 'wrong_document')
                    # Reads are authenticated-owner scoped. An explicit mismatched uid is also refused.
                    _require(doc.get('uid', self.uid) == self.uid, 'wrong_owner')
                # Detach documents from callback-owned mutable dictionaries.
                detached = deepcopy(doc)
                result[cid] = (snapshot.revision, _digest(detached), detached)
        return result

    def _live(self, doc, *, source=False):
        _require(doc is not None and not doc.get('deleted') and not doc.get('is_locked'), 'unavailable_document')
        _require(not source or doc.get('recording') is True, 'not_recording')

    def _listing(self, rid):
        chunks, cursor, seen = [], None, set()
        while True:
            self.budget.charge('listing_pages', 1)
            page = self._list_page(self.uid, rid, cursor, self.budget.limits.page_size, self.budget.deadline)
            self.budget.check()
            _require(
                isinstance(page, ListingPage) and len(page.chunks) <= self.budget.limits.page_size,
                'invalid_listing_page',
            )
            self.budget.charge('inspected_objects', len(page.chunks))
            # Metadata is JSON-only; detached before canonical resolution.
            chunks.extend(json.loads(_json(c)) for c in page.chunks)
            cursor = page.next_cursor
            if cursor is None:
                return chunks
            _require(isinstance(cursor, str) and bool(cursor) and cursor not in seen, 'listing_cursor_cycle')
            seen.add(cursor)

    def _key(self, rid, fid, chunk):
        # Canonical audio_chunk_entry omits bucket for the trusted primary bucket.
        # Fill ONLY the identity key, not the manifest input (which would change its hash).
        bucket = chunk.get('bucket', self.primary_bucket)
        path, generation = chunk.get('path'), chunk.get('generation')
        _require(isinstance(bucket, str) and bucket in self.allowed_buckets, 'unsupported_bucket')
        _require(isinstance(path, str) and bool(path), 'invalid_path')
        _require(type(generation) is int and generation > 0, 'invalid_generation')
        _require(
            not path.startswith('raw-live/')
            and not any(k.startswith(('raw_', 'projection', 'receipt', 'frame')) or k == 'pcm_sha256' for k in chunk),
            'unsupported_raw_projection',
        )
        batch = chunk.get('is_batch', False)
        _require(type(batch) is bool, 'invalid_store')
        store = 'batch' if batch else 'sync'
        _require(store in self.enabled_stores, 'disabled_store')
        span = chunk.get('span')
        _require(isinstance(span, dict), 'missing_span')
        _number(span['start'])
        _require(
            type(span['samples']) is int
            and span['samples'] > 0
            and type(span['sample_rate']) is int
            and span['sample_rate'] > 0,
            'invalid_span',
        )
        return SourceObjectKey(self.uid, rid, fid, store, bucket, path, generation, _json(chunk))

    def prepare(self):
        _require(self._state == 'new', 'invalid_state')
        try:
            self._prepare()
            self._state = 'ready'
            return self
        except Exception as exc:
            self.revoke()
            if isinstance(exc, InventoryRefusal):
                raise
            raise InventoryRefusal('invalid_metadata_or_adapter_failure') from exc

    def _prepare(self):
        owner_snap = self._read((self.conversation_id,))
        owner = owner_snap[self.conversation_id][2]
        self._live(owner)
        aliases, pieces = owner.get('audio_files'), owner.get('recording_pieces')
        _require(
            isinstance(aliases, list) and isinstance(pieces, list) and bool(aliases) and bool(pieces), 'malformed_v3'
        )
        _require(
            len(aliases) <= self.budget.limits.aliases and len(pieces) <= self.budget.limits.pieces,
            'budget_aliases_or_pieces',
        )
        by_pair = {}
        for alias in aliases:
            rid, fid = alias.get('recording_id'), alias.get('recording_file_id') or alias.get('id')
            _require(
                isinstance(rid, str)
                and bool(rid)
                and rid != self.conversation_id
                and isinstance(fid, str)
                and bool(fid),
                'unsupported_mixed_or_malformed_alias',
            )
            pair = (rid, fid)
            _require(pair not in by_pair or by_pair[pair] == alias, 'conflicting_alias')
            by_pair[pair] = alias
        rids = tuple(sorted({rid for rid, _ in by_pair}))
        _require(len(rids) <= self.budget.limits.sources, 'budget_sources')
        snapshots = {**owner_snap, **self._read(rids)}
        selected, origins, deletions, claims = {}, {}, {}, {}
        for rid in rids:
            recording = snapshots[rid][2]
            self._live(recording, source=True)
            deletions[rid] = _deletions(recording)
            claims[rid] = [
                _interval(_utc_seconds(c['start']), _utc_seconds(c['end']))
                for c in recording.get('claims', [])
                if c['conversation_id'] == self.conversation_id
            ]
            _require(bool(claims[rid]), 'missing_claim')
            files = recording.get('audio_files')
            _require(isinstance(files, list), 'missing_original_file')
            originals = {af['id']: af for af in files}
            _require(len(originals) == len(files), 'ambiguous_original_file')
            chunks = self._listing(rid)
            for pair, alias in by_pair.items():
                if pair[0] != rid:
                    continue
                original = originals.get(pair[1])
                _require(original is not None, 'missing_original_file')
                _require(
                    isinstance(original.get('source_fingerprint'), str)
                    and bool(original['source_fingerprint'])
                    and alias.get('source_fingerprint') == original['source_fingerprint'],
                    'missing_or_changed_fingerprint',
                )
                resolved = self._resolve_sources(dict(original), chunks)
                alias_resolved = self._resolve_sources(dict(alias), chunks)
                _require(bool(resolved) and _json(resolved) == _json(alias_resolved), 'manifest_disagreement')
                # Never let a callback manufacture objects absent from the actual listing.
                listed = {_json(c) for c in chunks}
                _require(all(_json(c) in listed for c in resolved), 'manifest_disagreement')
                keys = tuple(self._key(rid, pair[1], c) for c in resolved)
                _require(len(set(keys)) == len(keys), 'duplicate_objects')
                selected[pair] = keys
                origin = _utc_seconds(self._playback_origin(original, recording))
                duration = _number(original.get('duration'))
                _require(duration > 0, 'invalid_duration')
                origins[pair] = (origin, duration)
        owner_deleted = _deletions(owner)
        intervals = {}
        for piece in pieces:
            pair = (piece['recording_id'], piece['audio_file_id'])
            _require(pair in selected, 'missing_piece_alias')
            a, b = _interval(piece['start'], piece['end'])
            origin, duration = origins[pair]
            _require(0 <= a < b <= duration, 'piece_outside_file')
            allowed = [
                (max(origin + a, s), min(origin + b, e))
                for s, e in claims[pair[0]]
                if max(origin + a, s) < min(origin + b, e)
            ]
            intervals.setdefault(pair, []).extend(_subtract(allowed, deletions[pair[0]] + owner_deleted))
        _require(set(intervals) == set(selected), 'alias_without_piece')
        routes = []
        for pair, keys in selected.items():
            for store in sorted({key.store for key in keys}):
                routes.append(
                    SourceRoute(*pair, store, _union(intervals[pair]), tuple(k for k in keys if k.store == store))
                )
        self.budget.check()
        self.routes = tuple(routes)
        self._snapshots = {cid: (rev, digest) for cid, (rev, digest, _) in snapshots.items()}
        self.snapshot_digest = _digest(self._snapshots)

    def _ready(self):
        _require(self._state == 'ready', 'revoked_or_unprepared')
        self.budget.check()

    def authorize_window(self, segment_id, window, *, store):
        self._ready()
        _require(isinstance(segment_id, str) and bool(segment_id), 'invalid_segment')
        a, b = _interval(*window)
        _require(store in self.enabled_stores, 'disabled_store')
        touching = [r for r in self.routes if r.store == store and any(s < b and a < e for s, e in r.intervals)]
        _require(len(touching) == 1, 'ambiguous_or_missing_route')
        route = touching[0]
        _require(any(s <= a and b <= e for s, e in route.intervals), 'outside_authorized_intervals')
        # Selection remains metadata only; full decoded coverage is a separate proof.
        authority = WindowAuthority(segment_id, (a, b), route, self.snapshot_digest)
        _require(len(self._authorities) < self.budget.limits.authorities, 'budget_authorities')
        self._authorities.append(authority)
        return authority

    def _bound(self, authority):
        self._ready()
        _require(any(a is authority for a in self._authorities), 'unbound_authority')

    def chunks_for(self, authority):
        self._bound(authority)
        return authority.route.objects

    def cache_key(self, authority):
        self._bound(authority)
        return 'speaker-source-v1:' + _digest(
            {
                'uid': self.uid,
                'conversation_id': self.conversation_id,
                'snapshot': authority.snapshot_digest,
                'segment': authority.segment_id,
                'window': authority.window,
                'route': vars(authority.route) | {'objects': [vars(k) for k in authority.route.objects]},
            }
        )

    def revalidate(self, authorities=(), *, boundary):
        """Refresh ALL owner/source versions once at each caller-controlled phase.

        No phase result is reused across calls. A failure permanently revokes this
        invocation. Refresh is not a transaction or authorization to persist.
        """
        try:
            self._ready()
            _require(isinstance(boundary, str) and bool(boundary), 'invalid_boundary')
            for authority in authorities:
                self._bound(authority)
            current = self._read(tuple(self._snapshots))
            _require(
                {cid: (rev, digest) for cid, (rev, digest, _) in current.items()} == self._snapshots,
                'authority_changed',
            )
            return self.snapshot_digest
        except Exception as exc:
            self.revoke()
            if isinstance(exc, InventoryRefusal):
                raise
            raise InventoryRefusal('revalidation_failed') from exc

    def revoke(self):
        self._state = 'revoked'
        self.routes = ()
        self._authorities.clear()
        self._snapshots.clear()
        self.snapshot_digest = ''
