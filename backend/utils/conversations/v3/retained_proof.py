"""Invocation-local pre-discard proof for retained chunk-group replacements.

No reads, repair, clock inference, or source authorization. Refusal keeps every old
pair; the strict source reader remains responsible for refusing obsolete custody.
Coverage/manifest checks adapted from the former pure retained-inventory proof,
not its historical repair/normalization workflow.
"""

from datetime import timedelta
import math
from uuid import NAMESPACE_URL, uuid5

from utils.conversations.v3.outline import playback_origin, utc


class _Refusal(ValueError):
    pass


def _require(condition):
    if not condition:
        raise _Refusal()


def _number(value):
    _require(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value))
    return value


def _covered(left, right, spans):
    cursor = left
    for a, b in sorted(spans):
        if a > cursor:
            break
        cursor = max(cursor, b)
        if cursor >= right:
            return True
    return False


def _fields(file):
    return {k: v for k, v in file.items() if k not in {'id', 'recording_id', 'recording_file_id'}}


def _absolute(piece, alias, recording):
    left, right, duration = (_number(v) for v in (piece['start'], piece['end'], alias['duration']))
    _require(0 <= left < right <= duration)
    # An obsolete alias must supply its own origin, never the recording fallback.
    _require(alias.get('playback_start') is not None or alias.get('started_at') or alias.get('chunk_timestamps'))
    if alias.get('playback_start') is not None:
        _number(alias['playback_start'])
    for stamp in alias.get('chunk_timestamps') or []:
        _number(stamp)
    origin = playback_origin(alias, recording)
    return origin + timedelta(seconds=left), origin + timedelta(seconds=right)


def removable_pairs(uid, row, recordings, new_pieces, new_files):
    """Old (recording, file) pairs proven redundant by the candidate current pieces.

    Atomic refusal returns an empty set. Full source metadata equality, stamped
    fingerprints, absolute held claims and deletion-free coverage are mandatory.
    Manual windows may replace aliases but never borrow coverage beyond their stop.
    The caller must keep both old pieces AND aliases on refusal.
    """
    try:
        _require(row.get('v3_derived') and row.get('id'))
        _require(not any(row.get(k) for k in ('deleted', 'discarded', 'is_locked', 'v3_claims_transferred_to')))
        _require(all(row.get(k, uid) == uid for k in ('uid', 'user_id')))
        aliases = {}
        for alias in [*(row.get('audio_files') or []), *new_files]:
            rid, fid = alias.get('recording_id'), alias.get('recording_file_id')
            _require(rid and fid and rid in (row.get('v3_recording_ids') or []))
            _require(alias['id'] == str(uuid5(NAMESPACE_URL, rid + ':' + fid)))
            _require(all(alias.get(k, uid) == uid for k in ('uid', 'user_id')))
            key = rid, fid
            _require(key not in aliases or aliases[key] == alias)
            aliases[key] = alias
        current, stale = [], []
        for piece in [*(row.get('recording_pieces') or []), *new_pieces]:
            key = rid, fid = piece['recording_id'], piece['audio_file_id']
            recording, alias = recordings.get(rid), aliases[key]
            _require(recording and recording.get('id') == rid and recording.get('recording'))
            _require(all(recording.get(k, uid) == uid for k in ('uid', 'user_id')))
            _require(not any(recording.get(k) for k in ('deleted', 'is_locked')))
            inventory = recording.get('audio_files') or []
            _require(len({af['id'] for af in inventory}) == len(inventory))
            source = next((af for af in inventory if af['id'] == fid), None)
            bounds = _absolute(piece, alias, recording)
            held = [
                (utc(c['start']), utc(c['end']))
                for c in recording.get('claims') or []
                if c['conversation_id'] == row['id']
            ]
            _require(all(a < b for a, b in held) and _covered(*bounds, held))
            others = [
                (utc(c['start']), utc(c['end']))
                for c in recording.get('claims') or []
                if c['conversation_id'] != row['id']
            ]
            _require(all(a < b for a, b in others))
            _require(not any(a < bounds[1] and bounds[0] < b for a, b in others))
            deleted = [
                (utc(s['start']), utc(s['end']))
                for document in (row, recording)
                for s in document.get('deleted_spans') or []
            ]
            _require(all(a < b for a, b in deleted))
            _require(not any(a < bounds[1] and bounds[0] < b for a, b in deleted))
            if row.get('manual_end'):
                _require(utc(row['started_at']) <= bounds[0] < bounds[1] <= utc(row['finished_at']))
                if row.get('v3_manual_cut_at') is not None:
                    _require(bounds[1] <= utc(row['v3_manual_cut_at']))
            if source is None:
                stale.append((key, bounds))
                continue
            _require(isinstance(source.get('source_fingerprint'), str) and bool(source['source_fingerprint']))
            _require(_fields(alias) == _fields(source))
            spans = source.get('chunk_spans')
            if spans is not None:
                _require(isinstance(spans, list) and bool(spans))
                raw = [(_number(s['start']), _number(s['end'])) for s in spans]
                _require(all(a < b for a, b in raw))
                # No raw-to-playback clock inference across a missing chunk.
                _require(_covered(min(a for a, _ in raw), max(b for _, b in raw), raw))
            current.append((key, bounds))
        _require(
            {(p['recording_id'], p['audio_file_id']) for p in [*(row.get('recording_pieces') or []), *new_pieces]}
            == set(aliases)
        )
        for (rid, _), bounds in stale:
            _require(_covered(*bounds, [span for (source_rid, _), span in current if source_rid == rid]))
        return {key for key, _ in stale}
    except (_Refusal, KeyError, TypeError, ValueError, OverflowError, AttributeError):
        return set()
