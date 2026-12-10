"""Invocation-local encoded reader; no SDK, database, provider or legacy cache.

fetch_encoded(key, *, maximum_bytes, absolute_deadline) -> bytes
    Must pin key.bucket/path/generation, enforce maximum_bytes while streaming, honor the
    absolute deadline, and perform no hidden retries or fallback.
decode(data, *, key, sample_rate, max_pcm_bytes, deadline) -> bytes
    Must produce mono signed little-endian PCM16, with bounded decoder allocation
    and no truncation, resampling, padding, I/O or fallback. Return None on failure.
    The parent may adapt storage.decode_encoded_chunk_bytes with those bounds.

Whole encoded objects are fetched/decoded internally. Only inward-clipped samples
inside authority leave read(). Metadata duration is never decoded evidence.
Callbacks are trusted bounded adapters; post-return checks alone cannot bound
their transient allocations. This synchronous core is invocation-local, not
thread-safe. Call validate_clips immediately before consuming earlier evidence;
revocation cannot erase immutable bytes already returned to a caller. No atomic
persistence/freshness guarantee is made.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import json
import math

from utils.conversations.speaker_source_inventory import (
    InventoryRefusal,
    MetadataBudget,
    SourceObjectKey,
    WindowAuthority,
)


def _require(condition, reason):
    if not condition:
        raise InventoryRefusal(reason)


def _decimal(value):
    _require(type(value) in (int, float) and math.isfinite(value), 'invalid_reader_time')
    return Decimal(str(value))


@dataclass(frozen=True)
class ReaderLimits:
    download_attempts: int
    encoded_bytes: int
    pcm_bytes: int
    max_clip_seconds: float
    sample_rate: int = 16000

    def __post_init__(self):
        _require(
            all(
                type(v) is int and v > 0
                for v in (self.download_attempts, self.encoded_bytes, self.pcm_bytes, self.sample_rate)
            ),
            'invalid_reader_limits',
        )
        _require(_decimal(self.max_clip_seconds) > 0, 'invalid_clip_limit')


@dataclass
class ReaderBudget:
    """Share this object across readers, with the inventory's exact MetadataBudget.

    Encoded bytes reserve declared size BEFORE each download attempt, including
    failures; PCM bytes charge every full decode, never reset on cache hits.
    """

    metadata: MetadataBudget
    limits: ReaderLimits
    download_attempts: int = 0
    encoded_bytes: int = 0
    pcm_bytes: int = 0

    def check(self):
        self.metadata.check()

    def charge(self, kind, count):
        self.check()
        _require(type(count) is int and count >= 0, 'invalid_reader_charge')
        value = getattr(self, kind) + count
        _require(value <= getattr(self.limits, kind), 'budget_' + kind)
        setattr(self, kind, value)


@dataclass(frozen=True)
class SegmentClip:
    segment_id: str
    pcm: bytes
    sample_rate: int
    # Exact sample-boundary times, not the requested floating-point interval.
    measured_window: tuple[Decimal, Decimal]
    authority: WindowAuthority
    objects: tuple[SourceObjectKey, ...]


class SpeakerSourceReader:
    def __init__(self, *, inventory, budget, fetch_encoded, decode, reserve_pcm=None, release_pcm=None):
        _require(budget.metadata is inventory.budget, 'unshared_metadata_budget')
        self.inventory, self.budget = inventory, budget
        _require((reserve_pcm is None) == (release_pcm is None), 'unpaired_pcm_pool_hooks')
        self._fetch, self._decode = fetch_encoded, decode
        self._reserve_pcm, self._release_pcm = reserve_pcm, release_pcm
        self._reserved_pcm = 0
        self._closed = False
        self._cache = {}
        self._physical_metadata = {}
        self._clips = []
        self._revoked = False

    def close(self):
        """Idempotently release owned cache/pool bytes; keep inventory authority live.

        reserve_pcm(n) -> bool must atomically accept or refuse without allocating.
        release_pcm(n) -> None must be non-throwing. Both hooks are required together
        for a shared process pool. Local-only users may omit both. Reservations
        cover decoded objects AND retained output clips, not just encoded sizes.
        Caller-held clip bytes cannot be freed here; drop them after embedding.
        """
        self._closed = True
        self._cache.clear()
        self._physical_metadata.clear()
        self._clips.clear()
        reserved, self._reserved_pcm = self._reserved_pcm, 0
        if reserved and self._release_pcm is not None:
            self._release_pcm(reserved)

    def _reserve(self, count):
        if self._reserve_pcm is not None:
            _require(self._reserve_pcm(count) is True, 'shared_pcm_pool_exhausted')
            self._reserved_pcm += count

    def revoke(self):
        self._revoked = True
        try:
            self.close()
        finally:
            self.inventory.revoke()

    def _refresh(self, authorities, boundary):
        _require(not self._revoked and not self._closed, 'reader_revoked_or_closed')
        self.budget.check()
        self.inventory.revalidate(authorities, boundary=boundary)
        self.budget.check()

    def _span(self, key):
        _require(
            key.store in {'sync', 'batch'} and key.store in self.inventory.enabled_stores, 'unsupported_reader_store'
        )
        metadata = json.loads(key.metadata_json)
        _require(
            not key.path.startswith(('raw-', 'record-wal/'))
            and not any(
                k.startswith(('raw_', 'projection', 'receipt', 'frame')) or k == 'pcm_sha256' for k in metadata
            ),
            'unsupported_reader_projection',
        )
        span = metadata['span']
        rate, samples = span['sample_rate'], span['samples']
        _require(
            type(rate) is int and rate == self.budget.limits.sample_rate and type(samples) is int and samples > 0,
            'unsupported_reader_span',
        )
        start = _decimal(span['start'])
        size = metadata['size']
        _require(type(size) is int and size > 0, 'invalid_encoded_size')
        return start, start + Decimal(samples) / rate, samples, size

    def _pcm(self, key, authority):
        self._refresh((authority,), 'reader-before-cache')
        start, end, samples, size = self._span(key)
        physical = (key.uid, key.store, key.bucket, key.path, key.generation)
        prior = self._physical_metadata.setdefault(physical, key.metadata_json)
        _require(prior == key.metadata_json, 'contradictory_object_metadata')
        if key in self._cache:
            pcm = self._cache[key]
            self._refresh((authority,), 'reader-after-cache')
            return pcm
        self._refresh((authority,), 'reader-before-fetch')
        self.budget.charge('download_attempts', 1)
        self.budget.charge('encoded_bytes', size)
        encoded = self._fetch(key, maximum_bytes=size, absolute_deadline=self.budget.metadata.deadline)
        self._refresh((authority,), 'reader-after-fetch')
        _require(type(encoded) is bytes and len(encoded) == size, 'encoded_size_contradiction')
        expected = samples * 2
        _require(expected <= self.budget.limits.pcm_bytes - self.budget.pcm_bytes, 'budget_pcm_bytes')
        # Reserve before invoking a decoder: failures consume the same allowance.
        self.budget.charge('pcm_bytes', expected)
        self._reserve(expected)
        pcm = self._decode(
            encoded,
            key=key,
            sample_rate=self.budget.limits.sample_rate,
            max_pcm_bytes=expected,
            deadline=self.budget.metadata.deadline,
        )
        self._refresh((authority,), 'reader-after-decode')
        _require(type(pcm) is bytes and len(pcm) == expected, 'decoded_coverage_contradiction')
        self._cache[key] = pcm
        return pcm

    def _clip(self, authority):
        keys = self.inventory.chunks_for(authority)  # Reject foreign/forged authorities before I/O.
        a, b = map(_decimal, authority.window)
        _require(b - a <= _decimal(self.budget.limits.max_clip_seconds), 'clip_duration_limit')
        selected = []
        for key in keys:
            start, end, samples, size = self._span(key)
            if start < b and a < end:
                selected.append((start, end, key))
        selected.sort(key=lambda item: item[0])
        _require(bool(selected) and selected[0][0] <= a and b <= selected[-1][1], 'metadata_coverage_gap')
        _require(all(left[1] == right[0] for left, right in zip(selected, selected[1:])), 'metadata_gap_or_overlap')
        parts, used, measured_start, measured_end = [], [], None, None
        rate = self.budget.limits.sample_rate
        # Reserve output before allocating slices/join; conservative one-sample
        # rounding headroom, doubled for slice plus join peak allocations.
        self._reserve((int(((b - a) * rate).to_integral_value(rounding=ROUND_CEILING)) + 1) * 4)
        for start, end, key in selected:
            pcm = self._pcm(key, authority)
            first = int(((max(a, start) - start) * rate).to_integral_value(rounding=ROUND_CEILING))
            last = int(((min(b, end) - start) * rate).to_integral_value(rounding=ROUND_FLOOR))
            _require(first < last, 'empty_inward_clip')
            s, e = start + Decimal(first) / rate, start + Decimal(last) / rate
            _require(a <= s < e <= b and (measured_end is None or measured_end == s), 'decoded_coverage_gap')
            if measured_start is None:
                measured_start = s
            measured_end = e
            parts.append(pcm[first * 2 : last * 2])
            used.append(key)
        result = SegmentClip(
            authority.segment_id, b''.join(parts), rate, (measured_start, measured_end), authority, tuple(used)
        )
        _require(Decimal(len(result.pcm) // 2) / rate == measured_end - measured_start, 'decoded_window_contradiction')
        return result

    def read(self, authorities):
        """Return tuple[SegmentClip, ...], atomically for this batch or revoke all.

        Output allocation per call is bounded by the inventory authority cap
        times max_clip_seconds times sample_rate times two. Full decoded cache
        allocation is bounded by cumulative pcm_bytes.
        """
        try:
            # Bound iterable consumption too; never materialize arbitrary iterables.
            pending = []
            for authority in authorities:
                _require(
                    len(self._clips) + len(pending) < self.inventory.budget.limits.authorities,
                    'budget_reader_authorities',
                )
                pending.append(authority)
            pending = tuple(pending)
            _require(bool(pending), 'empty_reader_request')
            _require(len({a.segment_id for a in pending}) == len(pending), 'duplicate_reader_segment')
            self._refresh(pending, 'reader-before-read')
            clips = tuple(self._clip(a) for a in pending)
            self._refresh(pending, 'reader-after-read')
            self._clips.extend(clips)
            return clips
        except Exception as exc:
            self.revoke()
            if isinstance(exc, InventoryRefusal):
                raise
            raise InventoryRefusal('reader_adapter_failure') from exc

    def clip(self, authority):
        """Single-authority convenience; same checks as read, no fallback.

        Returns (pcm, (Decimal absolute_start, Decimal absolute_end)). Parent
        callers retaining evidence should prefer read()/validate_clips().
        """
        (clip,) = self.read((authority,))
        return clip.pcm, clip.measured_window

    def validate_clips(self, clips, *, boundary):
        """Revalidate returned evidence before use, including cache-hit evidence."""
        try:
            pending = []
            for clip in clips:
                _require(len(pending) < self.inventory.budget.limits.authorities, 'budget_reader_authorities')
                pending.append(clip)
            clips = tuple(pending)
            _require(all(any(c is issued for issued in self._clips) for c in clips), 'unbound_reader_clip')
            self._refresh(tuple(c.authority for c in clips), boundary)
            return clips
        except Exception as exc:
            self.revoke()
            if isinstance(exc, InventoryRefusal):
                raise
            raise InventoryRefusal('reader_validation_failure') from exc
