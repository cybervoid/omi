"""Invocation-local audio proof and embedding acquisition, not speaker identity policy."""

from __future__ import annotations
from utils.conversations.speaker_clips import MAX_CLIP_SECONDS, SAMPLE_RATE
from utils.conversations.speaker_sync_store import in_store
from utils.speakers import processing as speaker_evidence
import bisect
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple
import config.speaker_match_scores as match_scores
import numpy as np
from database.audio_timeline import COVERAGE_TOLERANCE_SECONDS
from models.conversation import Conversation
from models.transcript_segment import TranscriptSegment
from utils.conversations.audio_placement import AudioPlacement, manifest_inventory as _manifest_inventory
from utils.conversations.audio_inventory import (
    chunk_actual_bounds as _chunk_actual_bounds,
    finite_number as _finite_number,
    strict_pair_refusal,
    unreconciled_extents as _unreconciled_extents,
    window_covered as _window_covered,
)
from utils.observability import owner_recognition_diagnostics as owner_diagnostics
from utils.other.audio_chunks import AudioChunkReadSession
from utils.speaker_tag_prompts.clips import trim_pcm16
from utils.stt.conversation_speakers import MIN_EMBED_SECONDS

CacheEntries = Dict[str, Tuple[float, np.ndarray]]


@dataclass(frozen=True)
class AudioEvidenceOps:
    SAMPLE_RATE: Any
    COVERAGE_TOLERANCE_SECONDS: Any
    _window_covered: Any
    _unreconciled_extents: Any
    _manifest_inventory: Any
    _resolution_budget_policy: Any
    _started_at: Any
    _max_new_embeddings: Any
    iter_audio_chunk_pcm: Any
    _verified_clip: Any
    verified_speech_seconds: Any
    paced_clips: Any
    extract_embedding_from_bytes: Any
    _duration: Any
    resolver_reason: Any
    AudioChunkReadSession: Any
    per_window_evidence: Any
    time: Any
    httpx: Any
    logger: Any
    pcm_to_wav: Any
    EMBED_TIMEOUT_SECONDS: Any
    MAX_CONSECUTIVE_EMBED_FAILURES: Any
    PER_WINDOW_MAX_DOWNLOADS: Any
    PER_WINDOW_MAX_PCM_BYTES: Any
    PER_WINDOW_EMBED_RESERVE_SECONDS: Any
    MAX_ADVISORY_PLACEMENTS: Any


@dataclass
class EmbeddingDiagnostics:
    clip_skips: int = 0
    clip_too_short: int = 0
    chunk_boundary: int = 0
    embed_failures: int = 0
    clips: int = 0
    attempted: int = 0


def _embed_missing(
    uid: str,
    conversation: Conversation,
    pending: List[TranscriptSegment],
    cache: CacheEntries,
    deadline: float,
    *,
    ops: AudioEvidenceOps,
    placements: Optional[Mapping[str, AudioPlacement]] = None,
    keys: Optional[Mapping[str, str]] = None,
    session: Optional[AudioChunkReadSession] = None,
    diagnostics: Optional[EmbeddingDiagnostics] = None,
    evidence_seconds: Optional[Dict[str, float]] = None,
    measured_windows: Optional[Dict[str, Tuple[float, float]]] = None,
    max_attempts: Optional[int] = None,
    authorized_clip=None,
    source_inventory=None,
) -> Tuple[int, str]:
    """Embed ``pending`` segments from stored audio into ``cache``; returns (count, stop reason)."""
    diagnostics = diagnostics if diagnostics is not None else EmbeddingDiagnostics()
    _, cold_timeout = ops._resolution_budget_policy()
    started_at = ops._started_at(conversation)
    if started_at is None or not pending:
        return 0, 'none'
    if placements is None:

        def window_of(segment: TranscriptSegment) -> Tuple[float, float]:
            return (started_at + segment.start, started_at + segment.end)

        # Chunk placement bisects on midpoints, so order by midpoint, not start.
        pending = sorted(pending, key=lambda s: s.start + s.end)
        midpoints = [started_at + (s.start + s.end) / 2.0 for s in pending]
    else:

        def window_of(segment: TranscriptSegment) -> Tuple[float, float]:
            placement = placements.get(segment.id) if segment.id is not None else None
            if placement is None or placement.window is None:
                raise RuntimeError('embeddable segment lacks a trusted placement window')
            return placement.window

        pending = sorted(pending, key=lambda s: sum(window_of(s)))
        midpoints = [(window_of(s)[0] + window_of(s)[1]) / 2.0 for s in pending]
    done: set[str] = set()
    limit = ops._max_new_embeddings()
    embedded = 0
    failures = 0
    read_budget_stop = False

    def store_of(segment: TranscriptSegment) -> Optional[str]:
        placement = placements.get(segment.id) if placements and segment.id is not None else None
        return placement.store if placement else None

    def wanted(start: float, next_start: Optional[float]) -> bool:
        index = bisect.bisect_left(midpoints, start)
        return index < len(midpoints) and (next_start is None or midpoints[index] < next_start)

    def source_clips():
        nonlocal read_budget_stop
        if authorized_clip is not None:
            for segment in pending:
                if (
                    ops.time.monotonic() >= deadline
                    or embedded >= limit
                    or (max_attempts is not None and diagnostics.attempted >= max_attempts)
                ):
                    return
                if not authorized_clip.ready(segment):
                    read_budget_stop = True
                    return
                result = authorized_clip(segment)
                if result is None:
                    diagnostics.clip_skips += 1
                    continue
                clip, measured_window = result
                if len(clip) < MIN_EMBED_SECONDS * ops.SAMPLE_RATE * 2:
                    diagnostics.clip_too_short += 1
                    continue
                yield segment, clip, measured_window
            return

    base_ids: set[str] = set()

    def base_clips():
        if session is not None:

            def cached_chunks(read_session: AudioChunkReadSession):
                chunks = sorted(read_session.chunks, key=lambda c: c.get('span', {}).get('start', c['timestamp']))
                for index, chunk in enumerate(chunks):
                    if ops.time.monotonic() > deadline:
                        return
                    chunk_start = chunk.get('span', {}).get('start', chunk['timestamp'])
                    following = chunks[index + 1] if index + 1 < len(chunks) else None
                    next_start = following.get('span', {}).get('start', following['timestamp']) if following else None
                    if wanted(chunk_start, next_start):
                        pcm, _ = read_session.cache.get(chunk['path'], (None, 'missing_blob'))
                        if pcm:
                            yield chunk_start, pcm

            iterator = cached_chunks(session)
        else:
            # Rollback/legacy sync path retains its single-midpoint-chunk policy.
            iterator = ops.iter_audio_chunk_pcm(uid, conversation.id, wanted, sample_rate=ops.SAMPLE_RATE)
        for chunk_start, pcm in iterator:
            chunk_end = chunk_start + len(pcm) / (ops.SAMPLE_RATE * 2)
            first = bisect.bisect_left(midpoints, chunk_start)
            last = bisect.bisect_left(midpoints, chunk_end)
            for segment in pending[first:last]:
                # Chunks here mix stores; these assemble from their own store below.
                if store_of(segment):
                    continue
                abs_start, abs_end = window_of(segment)
                begin, end = max(abs_start, chunk_start), min(abs_end, chunk_end)
                if end - begin > MAX_CLIP_SECONDS:
                    middle = (begin + end) / 2.0
                    begin, end = middle - MAX_CLIP_SECONDS / 2, middle + MAX_CLIP_SECONDS / 2
                if end - begin < MIN_EMBED_SECONDS:
                    if session is None:
                        diagnostics.clip_skips += 1
                        if abs_end - abs_start >= MIN_EMBED_SECONDS:
                            diagnostics.chunk_boundary += 1
                        else:
                            diagnostics.clip_too_short += 1
                    continue
                clip = trim_pcm16(pcm, ops.SAMPLE_RATE, begin - chunk_start, end - chunk_start)
                if session is not None:
                    if len(clip) < MIN_EMBED_SECONDS * ops.SAMPLE_RATE * 2:
                        continue
                    if segment.id is not None:
                        base_ids.add(segment.id)
                actual_start = (
                    chunk_start + max(0, int(round((begin - chunk_start) * ops.SAMPLE_RATE))) / ops.SAMPLE_RATE
                )
                yield segment, clip, (actual_start, actual_start + len(clip) / (ops.SAMPLE_RATE * 2))

    def verified(segment: TranscriptSegment):
        assert session is not None  # Passed as the fallback only for a verified read session.
        windows: List[Tuple[float, float]] = []
        clip, reason = ops._verified_clip(session, *window_of(segment), windows=windows, store=store_of(segment))
        if clip is None:
            diagnostics.clip_skips += 1
            diagnostics.clip_too_short += reason == 'clip_too_short'
            diagnostics.chunk_boundary += reason == 'chunk_boundary'
        return (segment, clip, (windows[0][0], windows[-1][1])) if clip is not None and windows else None

    def speech_seconds(segment: TranscriptSegment) -> float:
        assert session is not None  # Ranking runs only with the verified fallback.
        return ops.verified_speech_seconds(
            session, *window_of(segment), store_of(segment), segment.speaker_word_seconds
        )

    with ops.httpx.Client(timeout=ops.EMBED_TIMEOUT_SECONDS) as client:
        if session is not None and ops.time.monotonic() > deadline:
            return embedded, 'budget'
        if session is not None and limit <= 0:
            return embedded, 'max_embeddings'
        fallback = verified if session is not None else None
        clips = (
            source_clips()
            if authorized_clip is not None
            else ops.paced_clips(
                base_clips(), pending, base_ids, fallback, lambda: deadline - ops.time.monotonic(), speech_seconds
            )
        )
        for segment, clip, measured_window in clips:
            segment_id = segment.id
            if segment_id is None or segment_id in done:
                continue
            diagnostics.clips += 1
            if ops.time.monotonic() >= deadline:
                return embedded, 'budget'
            if embedded >= limit or (max_attempts is not None and diagnostics.attempted >= max_attempts):
                return embedded, 'max_embeddings'
            first_cold_attempt = cold_timeout is not None and diagnostics.attempted == 0
            speaker_evidence.capture_energy(segment_id, clip)
            remaining = deadline - ops.time.monotonic()
            if remaining <= 0:
                return embedded, 'budget'
            request_timeout = min(cold_timeout if first_cold_attempt else ops.EMBED_TIMEOUT_SECONDS, remaining)
            diagnostics.attempted += 1
            request_started = ops.time.monotonic()
            try:
                vector = ops.extract_embedding_from_bytes(
                    ops.pcm_to_wav(clip, ops.SAMPLE_RATE),
                    client=client,
                    timeout=request_timeout,
                    # Source vectors must remain invocation-local; the helper
                    # otherwise caches before source/deadline revalidation.
                    **({'use_cache': False} if source_inventory is not None or cold_timeout is not None else {}),
                )
            except Exception as error:
                failures += 1
                diagnostics.embed_failures += 1
                ops.logger.warning(
                    'event=conversation_speaker_embed outcome=failed exception_type=%s', type(error).__name__
                )
                if first_cold_attempt or failures >= ops.MAX_CONSECUTIVE_EMBED_FAILURES:
                    return embedded, 'diarizer_unavailable'
                continue
            # HTTPX timeouts are per IO phase, not a total wall-clock timer.
            # Refuse late results before any cache/evidence publication.
            if ops.time.monotonic() >= deadline or ops.time.monotonic() - request_started > request_timeout:
                return embedded, 'budget'
            if source_inventory is not None:
                source_inventory.revalidate(boundary='after-embedding')
            failures = 0
            cache_key = keys.get(segment_id, segment_id) if keys is not None else segment_id
            if evidence_seconds is not None:
                try:
                    evidence_seconds[cache_key] = len(clip) / (ops.SAMPLE_RATE * 2)
                except Exception:
                    match_scores.record_failure(ops.logger)
            cache[cache_key] = (ops._duration(segment), np.asarray(vector, dtype=np.float32).reshape(-1))
            if measured_windows is not None:
                measured_windows[segment_id] = measured_window
            done.add(segment_id)
            embedded += 1
    if session is not None and ops.time.monotonic() > deadline:
        return embedded, 'budget'
    return embedded, 'budget' if read_budget_stop else 'complete'


def _verified_read_session(
    uid: str,
    conversation: Conversation,
    audio_files: Any,
    pending: List[TranscriptSegment],
    placements: Mapping[str, AudioPlacement],
    deadline: float,
    *,
    ops: AudioEvidenceOps,
) -> Optional[AudioChunkReadSession]:
    """Prove each window from generation-pinned PCM within one shared I/O budget.

    Validate the inventory once, then decode only objects that could intersect
    the requested windows. A failed window abstains; previously proven windows
    remain usable when another window is missing, ambiguous or over budget.
    """
    # Superseded by per-window abstention for the per_window_evidence cohort
    per_window = ops.per_window_evidence(uid, conversation.transcript_segments)
    owner_diagnostics.resolver_counts(
        inventory_mode='per_window' if per_window else 'strict', audio_store='conversation_id'
    )
    session = ops.AudioChunkReadSession(uid, conversation.id, ops.SAMPLE_RATE)
    session.deadline = min(session.deadline, deadline)
    if per_window:
        session.max_downloads = ops.PER_WINDOW_MAX_DOWNLOADS
        session.max_pcm_bytes = ops.PER_WINDOW_MAX_PCM_BYTES
    if not session.in_budget():
        ops.resolver_reason('read_budget')
        return None
    chunks = session.chunks
    if session.limit_hit or len(chunks) > ops.MAX_ADVISORY_PLACEMENTS:
        ops.resolver_reason('read_budget' if session.limit_hit else 'listing_limit')
        return None
    for chunk in chunks:
        generation = chunk.get('generation')
        if not isinstance(generation, int) or isinstance(generation, bool) or generation <= 0:
            ops.resolver_reason('inventory_metadata_invalid')
            return None
        if _finite_number(chunk.get('timestamp')) is None or not isinstance(chunk.get('path'), str):
            ops.resolver_reason('inventory_metadata_invalid')
            return None
        span = chunk.get('span')
        if span is not None and not isinstance(span, Mapping):
            ops.resolver_reason('inventory_metadata_invalid')
            return None
    expected = ops._manifest_inventory(audio_files)
    if expected is None:
        ops.resolver_reason('manifest_inventory_invalid')
        return None
    manifest_present = (
        isinstance(audio_files, Sequence) and not isinstance(audio_files, (str, bytes)) and len(audio_files) > 0
    )
    owner_diagnostics.inventory_counts(
        conversation.id, audio_files if manifest_present else (), len(expected), len(chunks)
    )
    if manifest_present and not per_window:
        if len(expected) != len(chunks):
            ops.resolver_reason('inventory_count_mismatch')
            return None
        predicate = strict_pair_refusal(expected, chunks)
        if predicate:
            owner_diagnostics.resolver_counts(inventory_predicate=predicate)
            ops.resolver_reason('inventory_pair_mismatch')
            return None
    bounds_by_path = {}
    for chunk in chunks:
        bounds = _chunk_actual_bounds(chunk)
        if bounds is None:
            ops.resolver_reason('inventory_metadata_invalid')
            return None
        bounds_by_path[chunk['path']] = bounds
    unreconciled = ops._unreconciled_extents(expected, chunks) if manifest_present and per_window else []
    verified: set[str] = set()
    decoded: Dict[str, Tuple[float, float]] = {}
    rejected_extents: List[Tuple[float, float]] = []
    refusals: Counter = Counter()
    first_refusal = None
    for segment in pending:
        if per_window:
            session.deadline = min(
                session.deadline, deadline - ops.PER_WINDOW_EMBED_RESERVE_SECONDS * (len(verified) + 1)
            )
        placement = placements.get(segment.id) if segment.id is not None else None
        window = placement.window if placement is not None else None
        if window is None:
            first_refusal = first_refusal or 'no_proven_window'
            refusals['no_proven_window'] += 1
            continue
        if any(start < window[1] and end > window[0] for start, end in unreconciled):
            owner_diagnostics.resolver_counts(inventory_predicate='unreconciled_extent')
            first_refusal = first_refusal or 'inventory_pair_mismatch'
            refusals['inventory_pair_mismatch'] += 1
            continue
        extents = []
        refusal = None
        for chunk in chunks:
            if placement and placement.store and not in_store(chunk, placement.store):
                continue
            start, upper_end = bounds_by_path[chunk['path']]
            # Unknown Opus durations are deliberately unbounded: never assume
            # the next filename proves the previous object's end/non-overlap.
            if start >= window[1] or (upper_end is not None and upper_end <= window[0]):
                continue
            extent = decoded.get(chunk['path'])
            if extent is None:
                pcm = session.fetch(chunk['path'])
                if pcm is None or len(pcm) % 2 or session.limit_hit:
                    # fetch caches before the decoded-proof checks. Rejected
                    # bytes must not reach a later boundary-assembled clip.
                    session.cache[chunk['path']] = (None, 'decode_failed')
                    refusal = (
                        'read_budget'
                        if session.limit_hit
                        else {
                            'missing_blob': 'blob_missing',
                            'decode_failed': 'blob_decode_failed',
                            'download_failed': 'blob_read_failed',
                        }.get(session.reason, 'blob_decode_failed')
                    )
                    break
                duration = len(pcm) / (ops.SAMPLE_RATE * 2)
                if isinstance(chunk.get('span'), Mapping):
                    if upper_end is None or abs(duration - (upper_end - start)) > 0.002:
                        session.cache[chunk['path']] = (None, 'decode_failed')
                        rejected_extents.append((start, max(upper_end or start, start + duration)))
                        refusal = 'decoded_duration_mismatch'
                        break
                # Actual decoded samples, rather than a declared rounded end,
                # are the authority for coverage and overlap checks.
                extent = (start, start + duration)
                decoded[chunk['path']] = extent
            extents.append(extent)
        if refusal is None:
            for index, first in enumerate(extents):
                if any(
                    min(first[1], second[1], window[1]) - max(first[0], second[0], window[0])
                    > ops.COVERAGE_TOLERANCE_SECONDS
                    for second in extents[index + 1 :]
                ):
                    refusal = 'decoded_overlap'
                    break
        if refusal is None and not ops._window_covered(extents, *window):
            refusal = 'decoded_coverage_hole'
        if refusal is None and segment.id is not None:
            verified.add(segment.id)
        else:
            first_refusal = first_refusal or refusal
            refusals[refusal or 'no_proven_window'] += 1
    # A contradiction discovered later also revokes earlier provisional proof.
    # Keep its observed extent even after its PCM is removed from the cache.
    verified.difference_update(
        segment_id
        for segment_id, placement in placements.items()
        if (window := placement.window) is not None
        and any(start < window[1] and end > window[0] for start, end in rejected_extents)
    )
    ops.logger.info(
        'event=conversation_speaker_audio_evidence pending=%d verified=%d refused=%d '
        'downloads=%d bytes=%d read_budget_hit=%s reason=%s refusals=%s',
        len(pending),
        len(verified),
        len(pending) - len(verified),
        getattr(session, 'downloads', 0),
        getattr(session, 'bytes', 0),
        session.limit_hit,
        first_refusal or 'none',
        dict(refusals),
    )
    if not verified:
        ops.resolver_reason(first_refusal or 'no_proven_window')
        if per_window:
            session.release_pcm()
        return None
    session.verified_segment_ids = verified
    return session
