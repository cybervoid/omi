"""Real planner fresh-card -> later upload tests; synthetic metadata only."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from utils.conversations.v3 import planner, retained_proof

NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)


def audio(fid, offset=0, duration=20):
    return {
        'id': fid,
        'playback_start': (NOW + timedelta(seconds=offset)).timestamp(),
        'duration': duration,
        'source_fingerprint': 'synthetic-' + fid,
        'chunk_timestamps': [(NOW + timedelta(seconds=offset)).timestamp()],
    }


def fixture():
    source = {
        'id': 'r',
        'recording': True,
        'uid': 'owner',
        'source': 'omi',
        'started_at': NOW,
        'finished_at': NOW + timedelta(seconds=20),
        'audio_files': [audio('first-group')],
    }
    line = {
        'conversation_id': 'r',
        'start': NOW,
        'end': NOW + timedelta(seconds=20),
        'text': 'synthetic words',
        'segment': {'id': 'line', 'text': 'synthetic words'},
    }
    window = {
        'lines': [line],
        'finished': True,
        'kind': 'conversation',
        'title': 'Synthetic',
        'line': 'Synthetic overview',
        'people': [],
        'sections': [],
    }
    row = planner.build('owner', window, {'r': source})
    row['status'] = 'completed'
    source['claims'] = [{'conversation_id': row['id'], 'start': NOW, 'end': NOW + timedelta(seconds=20)}]
    source['audio_files'] = [audio('second-group', -10, 40)]
    return window, row, {'r': source}


def rebuild(window, row, recordings):
    before = deepcopy((window, row, recordings))
    result = planner.build('owner', window, recordings, row)
    expected = deepcopy(before)
    # The only permitted planner side effect is the native invocation-local
    # exact-input obligation, and only when retained custody was discarded.
    removed = ids(row) - ids(result)
    if removed:
        expected[2]['r']['_v3_exact_capture_input'] = True
    assert (window, row, recordings) == expected
    return result


def ids(row):
    return {p['audio_file_id'] for p in row['recording_pieces']}


def kept(result, original):
    assert 'first-group' in ids(result)
    assert original['audio_files'][0] in result['audio_files']
    assert original['recording_pieces'][0] in result['recording_pieces']
    assert result['transcript_segments'] == original['transcript_segments']


@pytest.mark.parametrize('refined', [False, True])
def test_current_card_second_upload_noncovering_group_keeps_custody(refined):
    window, row, recordings = fixture()
    row['v3_refined'] = refined
    recordings['r']['audio_files'] = [audio('second-group', 10, 10)]
    result = rebuild(window, row, recordings)
    kept(result, row)
    assert 'second-group' in ids(result)


@pytest.mark.parametrize('manual', [False, True])
def test_full_absolute_held_coverage_replaces_only_obsolete_alias(manual):
    window, row, recordings = fixture()
    row['manual_end'] = window['manual_end'] = manual
    if manual:
        row[planner.CUT_FIELD] = NOW + timedelta(seconds=20)
    result = rebuild(window, row, recordings)
    assert ids(result) == {'second-group'}
    assert len(result['audio_files']) == 1
    assert result['recording_pieces'][0]['start'] == 10
    assert result['recording_pieces'][0]['end'] == 30
    assert result['started_at'] == row['started_at']
    assert result['finished_at'] == row['finished_at']
    assert result['manual_end'] == manual
    assert result['transcript_segments'] == row['transcript_segments']
    if manual:
        assert result[planner.CUT_FIELD] == row[planner.CUT_FIELD]
        assert result['structured']['overview'] == ''  # native upstream manual notes policy


@pytest.mark.parametrize(
    'failure',
    [
        'deleted',
        'row_deleted',
        'chunk_hole',
        'held_hole',
        'foreign_claim',
        'conflicting_claim',
        'foreign_owner',
        'unstamped',
        'manual_stop',
    ],
)
def test_current_replacement_cannot_hide_holes_or_cross_stop(failure):
    window, row, recordings = fixture()
    recording = recordings['r']
    if failure == 'deleted':
        recording['deleted_spans'] = [{'start': NOW + timedelta(seconds=9), 'end': NOW + timedelta(seconds=10)}]
    elif failure == 'row_deleted':
        row['deleted_spans'] = [{'start': NOW, 'end': NOW + timedelta(seconds=1)}]
    elif failure == 'conflicting_claim':
        recording['claims'].append({'conversation_id': 'other', 'start': NOW, 'end': NOW + timedelta(seconds=1)})
    elif failure == 'chunk_hole':
        recording['audio_files'][0]['chunk_spans'] = [{'start': 0, 'end': 19}, {'start': 20, 'end': 40}]
    elif failure == 'held_hole':
        recording['claims'] = [
            {'conversation_id': row['id'], 'start': NOW, 'end': NOW + timedelta(seconds=9)},
            {'conversation_id': row['id'], 'start': NOW + timedelta(seconds=10), 'end': NOW + timedelta(seconds=20)},
        ]
    elif failure == 'foreign_claim':
        recording['claims'][0]['conversation_id'] = 'other'
    elif failure == 'foreign_owner':
        recording['uid'] = 'other'
    elif failure == 'unstamped':
        recording['audio_files'][0].pop('source_fingerprint')
    elif failure == 'manual_stop':
        row['manual_end'] = window['manual_end'] = True
        row[planner.CUT_FIELD] = NOW + timedelta(seconds=15)
    kept(rebuild(window, row, recordings), row)


def test_current_pointer_manifest_must_match_exact_owner_snapshot():
    window, row, recordings = fixture()
    result = rebuild(window, row, recordings)
    # Even a same-id current pointer with a changed generation cannot prove custody.
    combined = {
        **row,
        'audio_files': [*row['audio_files'], *result['audio_files']],
        'recording_pieces': [*row['recording_pieces'], *result['recording_pieces']],
    }
    recordings['r']['audio_files'][0]['storage_generation'] = 'later'
    assert retained_proof.removable_pairs('owner', combined, recordings, [], []) == set()
    recordings['r']['audio_files'][0].pop('storage_generation')
    assert retained_proof.removable_pairs('owner', combined, recordings, [], []) == {('r', 'first-group')}


def test_source_alias_without_piece_does_not_disappear():
    window, row, recordings = fixture()
    row['recording_pieces'] = []
    kept_alias = row['audio_files'][0]
    result = rebuild(window, row, recordings)
    assert kept_alias in result['audio_files']


def test_missing_old_clock_does_not_borrow_current_recording_origin():
    window, row, recordings = fixture()
    row['audio_files'][0].pop('playback_start')
    row['audio_files'][0].pop('chunk_timestamps')
    kept(rebuild(window, row, recordings), row)


def test_same_id_changed_current_pointer_keeps_old_manifest_evidence():
    window, row, recordings = fixture()
    recordings['r']['audio_files'] = [audio('first-group')]
    recordings['r']['audio_files'][0]['storage_generation'] = 'later'
    result = rebuild(window, row, recordings)
    assert result['audio_files'] == row['audio_files']
    assert 'storage_generation' not in result['audio_files'][0]


def test_union_of_two_current_groups_can_prove_full_replacement():
    window, row, recordings = fixture()
    recordings['r']['audio_files'] = [audio('left', 0, 10), audio('right', 10, 10)]
    result = rebuild(window, row, recordings)
    assert ids(result) == {'left', 'right'}
    assert len(result['audio_files']) == 2
