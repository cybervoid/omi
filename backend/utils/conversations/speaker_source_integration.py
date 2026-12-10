"""Placement policy bridge for invocation-local source evidence.

No legacy session/cache receives donor PCM. Store policy remains the caller's
existing placement policy; this layer can only narrow its proven windows.
"""

from decimal import Decimal
import json
import logging

from utils.conversations.audio_inventory import chunk_actual_bounds
from utils.conversations.speaker_source_inventory import InventoryRefusal

logger = logging.getLogger(__name__)


def _covered(bounds, window):
    bounds.sort()
    cursor = window[0]
    prior_end = None
    for start, end in bounds:
        if end <= window[0] or start >= window[1]:
            continue
        if prior_end is not None and start < prior_end:
            return False
        if start > cursor:
            return False
        cursor = max(cursor, end)
        prior_end = end
    return cursor >= window[1]


def _covers(route, window):
    chunks = [json.loads(key.metadata_json) for key in route.objects]
    bounds = [chunk_actual_bounds(chunk) for chunk in chunks]
    if not bounds or any(b is None or b[1] is None for b in bounds):
        return False
    # Preserve every existing refusal. Exact and float arithmetic can disagree
    # in either direction; this preflight may only narrow authority.
    if not _covered(bounds, window):
        return False
    exact = []
    for chunk in chunks:
        span = chunk['span']  # Already validated by inventory preparation.
        if span['sample_rate'] != 16000:
            return False
        start = Decimal(str(span['start']))
        exact.append((start, start + Decimal(span['samples']) / span['sample_rate']))
    # Match the unchanged reader. Float equality is not sample-clock proof.
    return _covered(exact, tuple(Decimal(str(t)) for t in window))


def authorize_placements(inventory, placements, segments):
    from config.batch_conversation_speakers import BATCH_CONVERSATION_SCOPE
    from config.refactor_modes import default_on
    from utils.conversations.speaker_sync_store import SPEAKER_BATCH_STORE_ENV

    by_id = {s.id: s for s in segments}
    authorities = {}
    for sid, placement in placements.items():
        inventory.budget.check()
        if placement.window is None:
            continue
        start, end = placement.window
        segment = by_id.get(sid)
        if segment is None:
            continue
        scope = segment.speaker_id_scope or ''
        provider = getattr(segment, 'provider_speaker', None) or {}
        if not scope or scope.startswith(BATCH_CONVERSATION_SCOPE):
            scope = provider.get('scope') or ''
        required_store = None
        if scope.startswith('sync:'):
            if scope == 'sync:':
                continue
            required_store = 'sync'
        elif scope.startswith('final:batch:'):
            if not default_on(SPEAKER_BATCH_STORE_ENV):
                continue
            required_store = provider.get('timing_store')
            if scope == 'final:batch:' or required_store not in ('sync', 'batch'):
                continue
        # locate's legacy file-clock reason is not a storage declaration.
        # Native final:batch timing_store=batch selects batch; explicit sync
        # audio provenance still vetoes that selection below.
        if (placement.reason == 'sync' and required_store != 'batch') or (
            getattr(segment, 'audio_source', None) or {}
        ).get('type') == 'sync':
            if required_store not in (None, 'sync'):
                continue
            required_store = 'sync'
        if required_store is not None and placement.store not in (None, required_store):
            continue
        chosen_store = required_store or placement.store
        stores = (chosen_store,) if chosen_store else tuple(sorted(inventory.enabled_stores))
        candidates = []
        for store in stores:
            try:
                authority = inventory.authorize_window(sid, (start, end), store=store)
            except InventoryRefusal:
                inventory.budget.check()
                continue
            if _covers(authority.route, authority.window):
                candidates.append(authority)
        if len(candidates) == 1:
            authority = candidates[0]
            if end - start > 15.0:
                middle = (start + end) / 2.0
                authority = inventory.authorize_window(sid, (middle - 7.5, middle + 7.5), store=authority.route.store)
            authorities[sid] = authority
    return authorities


def make_reader(sources, *, deadline, authorities):
    import time
    from utils.conversations.speaker_source_reader import SpeakerSourceReader, ReaderBudget, ReaderLimits
    from utils.other.audio_chunks import AudioChunkReadSession, MAX_SPEAKER_BYTES
    from utils.conversations.speaker_source_decode import decode_bounded

    pool = AudioChunkReadSession(sources.inventory.uid, sources.inventory.conversation_id, 16000)
    pool.max_pcm_bytes = 128 * 1024 * 1024
    limits = ReaderLimits(
        download_attempts=600, encoded_bytes=MAX_SPEAKER_BYTES, pcm_bytes=pool.max_pcm_bytes, max_clip_seconds=15.0
    )

    reader = SpeakerSourceReader(
        inventory=sources.inventory,
        budget=ReaderBudget(sources.inventory.budget, limits),
        fetch_encoded=sources.fetch_encoded,
        decode=decode_bounded,
        reserve_pcm=pool._reserve_pcm,
        release_pcm=lambda count: pool.release_pcm(),
    )

    class Clips:
        def ready(self, segment):
            authority = authorities[segment.id]
            selected = [
                json.loads(key.metadata_json)
                for key in authority.route.objects
                if (bounds := chunk_actual_bounds(json.loads(key.metadata_json))) is not None
                and bounds[0] < authority.window[1]
                and authority.window[0] < bounds[1]
            ]
            count = len(selected)
            encoded = sum(c['size'] for c in selected)
            decoded = sum(c['span']['samples'] * 2 for c in selected)
            output = int((authority.window[1] - authority.window[0]) * 16000 + 1) * 4
            budget = sources.inventory.budget
            # Four read/consume refreshes plus four refreshes per fresh object;
            # leave two complete refreshes for grouping and final projection.
            needed = len(sources.snapshots) * (6 + 4 * count)
            stop_reason = ''

            def check(reason, allowed):
                nonlocal stop_reason
                if not allowed:
                    stop_reason = reason
                return allowed

            # Preserve the original predicate order and short-circuit behavior.
            ready = (
                check('documents', budget.documents + needed <= budget.limits.documents)
                and check('deadline', time.monotonic() + 0.5 < deadline)
                and check('downloads', reader.budget.download_attempts + count <= limits.download_attempts)
                and check('encoded_bytes', reader.budget.encoded_bytes + encoded <= limits.encoded_bytes)
                and check('decoded_pcm', reader.budget.pcm_bytes + decoded <= limits.pcm_bytes)
                and check('shared_pcm', pool.pcm_bytes + decoded + output <= pool.max_pcm_bytes)
            )
            if not ready and not getattr(self, '_budget_stop_logged', False):
                self._budget_stop_logged = True
                try:
                    # Once per invocation, numeric local counters only. No IDs,
                    # paths, payloads, queries, model calls or durable writes.
                    logger.info(
                        'event=speaker_source_budget_stop phase=before_clip reason=%s '
                        'documents_used=%d documents_reserved=%d documents_limit=%d '
                        'downloads_used=%d objects_reserved=%d downloads_limit=%d '
                        'encoded_used=%d encoded_reserved=%d encoded_limit=%d '
                        'decoded_pcm_used=%d decoded_pcm_reserved=%d decoded_pcm_limit=%d '
                        'shared_pcm_used=%d shared_pcm_reserved=%d shared_pcm_limit=%d',
                        stop_reason,
                        budget.documents,
                        needed,
                        budget.limits.documents,
                        reader.budget.download_attempts,
                        count,
                        limits.download_attempts,
                        reader.budget.encoded_bytes,
                        encoded,
                        limits.encoded_bytes,
                        reader.budget.pcm_bytes,
                        decoded,
                        limits.pcm_bytes,
                        pool.pcm_bytes,
                        decoded + output,
                        pool.max_pcm_bytes,
                    )
                except Exception:
                    pass  # Optional telemetry cannot change a readiness decision.
            return ready

        def __call__(self, segment):
            authority = authorities[segment.id]
            clip = reader.read((authority,))[0]
            reader.validate_clips((clip,), boundary='before-embedding')
            return clip.pcm, tuple(float(t) for t in clip.measured_window)

        def close(self):
            reader.close()

    return Clips()
