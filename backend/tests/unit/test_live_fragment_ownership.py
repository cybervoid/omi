"""Synthetic live-only fragment ownership regressions; no media, providers or replay IO."""

from copy import deepcopy

import pytest

from models.capture_window_proof import CaptureWindowProof
from models.live_segment_ownership import can_join_live_audio
from utils.conversations.audio_placement import capture_window
from models.transcript_segment import TranscriptSegment, transcript_segment_for_client
from tests.unit.test_speaker_source_reader import Fixture, T
from utils.conversations.speaker_source_inventory import InventoryRefusal
from utils.manual_speaker_assignments import merge_live_segments


def segment(sid, start=0, end=1, *, window=True, speaker=0, text='unfinished words'):
    row = dict(
        id=sid, text=text, start=start, end=end, speaker=f'SPEAKER_{speaker:02}', speaker_id=speaker, is_user=False
    )
    if window:
        row.update(audio_capture_start=100 + start, audio_capture_end=100 + end)
    return row


@pytest.mark.parametrize('gap', [0.2, 1.0, 5.0])
@pytest.mark.parametrize('known', ['both', 'left', 'right'])
def test_gap_and_unknown_side_never_poison_known(gap, known):
    a, b = segment('a', window=known != 'right'), segment('b', 1 + gap, 2 + gap, window=known != 'left')
    before = deepcopy([a, b])
    result = merge_live_segments([a], [b], {})
    assert result.segments == [TranscriptSegment(**s).model_dump() for s in before]
    assert result.removed_ids == [] and result.absorbed_into == {}
    assert [a, b] == before


@pytest.mark.parametrize(
    'texts',
    [
        ('A long unfinished phrase', 'yes. Another sentence.'),
        ('A long unfinished phrase', 'yes'),
        ('Done. hi', 'a much longer continuation.'),
        ('hi', 'a much longer continuation.'),
    ],
)
@pytest.mark.parametrize('kind', ['capture', 'sync'])
def test_partial_and_whole_cross_speaker_moves_preserve_extent(texts, kind):
    a, b = segment('a', text=texts[0], window=kind == 'capture'), segment(
        'b', 1, 2, speaker=1, text=texts[1], window=kind == 'capture'
    )
    if kind == 'sync':
        a['audio_source'] = dict(type='sync', start=100, end=101)
        b['audio_source'] = dict(type='sync', start=101, end=102)
    result = merge_live_segments([a], [b], {})
    assert [(s['id'], s['text'], s['start'], s['end']) for s in result.segments] == [
        ('a', texts[0], 0, 1),
        ('b', texts[1], 1, 2),
    ]
    assert result.removed_ids == []


@pytest.mark.parametrize('start', [0.8, 1.0])
def test_continuous_capture_joins_with_original_union_rules(start):
    result = merge_live_segments([segment('a')], [segment('b', start, 2)], {})
    assert len(result.segments) == 1
    assert (result.segments[0]['audio_capture_start'], result.segments[0]['audio_capture_end']) == (100, 102)
    assert result.removed_ids == ['b'] and result.absorbed_into == {'b': 'a'}


@pytest.mark.parametrize('mode', ['continuous', 'unknown', 'gap', 'offset', 'invalid'])
def test_sync_source_joins_only_when_source_and_display_extent_match(mode):
    a, b = segment('a', window=False), segment('b', 1, 2, window=False)
    a['audio_source'] = dict(type='sync', start=100, end=101)
    if mode != 'unknown':
        b['audio_source'] = dict(type='sync', start=101, end=102)
    if mode == 'gap':
        b.update(start=1.2, end=2.2, audio_source=dict(type='sync', start=101.2, end=102.2))
    if mode == 'offset':
        b['audio_source']['end'] = 103
    if mode == 'invalid':
        b['audio_source']['start'] = 102
    result = merge_live_segments([a], [b], {})
    assert len(result.segments) == (1 if mode == 'continuous' else 2)
    if mode == 'continuous':
        assert result.segments[0]['audio_source'] == dict(type='sync', start=100, end=102)
        assert (result.segments[0]['start'], result.segments[0]['end']) == (0, 2)


def test_proof_union_tail_rehydration_and_restart(monkeypatch):
    monkeypatch.setenv('LIVE_CAPTURE_WINDOW_MERGE_UNION', 'true')
    a, b = segment('a'), segment('b', 1.2, 2)
    proofs = {
        'a': CaptureWindowProof('e', (100, 101), (100, 101)),
        'b': CaptureWindowProof('e', (101.2, 102), (100, 103)),
    }
    result = merge_live_segments([a], [b], {}, capture_proofs=proofs)
    assert len(result.segments) == 1 and result.capture_proofs['a'].window == (100, 102)
    assert '_capture_merge_proof' not in str(result.segments)
    c = segment('c', 2.2, 3)
    more = dict(result.capture_proofs, c=CaptureWindowProof('e', (102.2, 103), (100, 103)))
    assert len(merge_live_segments(result.segments, [c], {}, capture_proofs=more).segments) == 1
    assert len(merge_live_segments(result.segments, [c], {}).segments) == 2


@pytest.mark.parametrize('proof_case', ['different_epoch', 'partial_snapshot', 'one_sided', 'stale'])
def test_explicit_unproved_union_fails_closed(monkeypatch, proof_case):
    monkeypatch.setenv('LIVE_CAPTURE_WINDOW_MERGE_UNION', 'true')
    a, b = segment('a'), segment('b', 1.2, 2)
    proofs = {
        'a': CaptureWindowProof('e', (100, 101), (100, 103)),
        'b': CaptureWindowProof('e', (101.2, 102), (100, 103)),
    }
    if proof_case == 'different_epoch':
        proofs['b'] = CaptureWindowProof('other', (101.2, 102), (100, 103))
    if proof_case == 'partial_snapshot':
        proofs = {
            'a': CaptureWindowProof('e', (100, 101), (100, 101)),
            'b': CaptureWindowProof('e', (101.2, 102), (101.2, 102)),
        }
    if proof_case == 'one_sided':
        proofs.pop('b')
    if proof_case == 'stale':
        proofs['a'] = CaptureWindowProof('e', (99, 101), (99, 103))
    assert len(merge_live_segments([a], [b], {}, capture_proofs=proofs).segments) == 2


def test_default_combiner_legacy_policy_is_unchanged():
    result = TranscriptSegment.combine_segments(
        [TranscriptSegment(**segment('a'))], [TranscriptSegment(**segment('b', 1.2, 2))]
    )
    assert len(result.segments) == 1 and result.segments[0].capture_window_bounds() is None


def test_manual_decision_and_replay_receipt_keep_ownership():
    a, b = segment('a'), segment('b', 1.2, 2)
    receipt = {'speakers': {'0': {'generation': 1, 'person_id': 'synthetic-person', 'is_user': False}}}
    result = merge_live_segments([a], [b], receipt)
    assert [s['id'] for s in result.segments] == ['a', 'b']
    assert all(s['person_id'] == 'synthetic-person' for s in result.segments)
    retry = merge_live_segments(result.segments, [a, b, b], receipt)
    assert retry.segments == result.segments and retry.created_ids == set()


def test_storage_public_privacy_and_proof_transience():
    model = TranscriptSegment(**segment('a'))
    model.capture_merge_proof = CaptureWindowProof('e', (100, 101), (100, 102))
    storage = model.model_dump()
    assert storage['audio_capture_start'] == 100
    assert TranscriptSegment(**storage).capture_merge_proof is None
    for public in (model.model_dump(mode='json'), transcript_segment_for_client(storage)):
        assert 'audio_capture_start' not in public and 'audio_source' not in public
        assert '_capture_merge_proof' not in public


@pytest.mark.parametrize('case', ['overrun_32ms', 'overlap_3ms'])
def test_sync_boundary_refusal_before_audio_read(case):
    spans = ((0, 6.208),) if case == 'overrun_32ms' else ((0, 6.208), (6.205, 6.0))

    def integral_samples(chunks):
        # Fixture seconds are decimal floats; production requires integer samples.
        # These endpoints are exact at 16 kHz: conversion changes type, not extent.
        for chunk in chunks:
            samples = chunk['span']['samples']
            assert samples == int(samples)
            chunk['span']['samples'] = int(samples)

    fixture = Fixture(spans=spans, mutate=integral_samples)
    window = (T, T + 6.240219) if case == 'overrun_32ms' else (T + 6.206, T + 10.606)
    with pytest.raises(InventoryRefusal):
        fixture.reader.read((fixture.inv.authorize_window('synthetic-segment', window, store='sync'),))
    assert fixture.fetches == [] and fixture.decodes == []


@pytest.mark.parametrize(
    'bounds,display',
    [
        ((100.5, 101.5), (2, 3)),  # review counterexample: capture shorter than output
        ((101, 102), (0.25, 0.5)),  # opposite direction: capture longer than output
        ((101, 104), (1, 2)),  # invalid input must not hide in a valid union
        ((101, 102), (0, 0.75)),  # touching capture with incompatible display overlap
        ((100, 101), (2, 3)),  # nested capture union
    ],
)
@pytest.mark.parametrize('proofs_on', [False, True])
@pytest.mark.parametrize('decided', [False, True])
def test_capture_clock_mismatch_retains_usable_atoms(monkeypatch, bounds, display, proofs_on, decided):
    monkeypatch.setenv('LIVE_CAPTURE_WINDOW_MERGE_UNION', 'true')
    a, b = segment('a'), segment('b', *display)
    b.update(audio_capture_start=bounds[0], audio_capture_end=bounds[1])
    for row in (a, b):
        row['provider_speaker'] = {'id': 0, 'scope': 'synthetic'}
    before = deepcopy([a, b])
    proofs = (
        {
            row['id']: CaptureWindowProof('e', (row['audio_capture_start'], row['audio_capture_end']), (99, 105))
            for row in before
        }
        if proofs_on
        else {}
    )
    receipt = {'speakers': {'0': {'generation': 1, 'person_id': 'person', 'is_user': False}}} if decided else {}
    result = merge_live_segments([a], [b], receipt, capture_proofs=proofs)
    assert result.removed_ids == [] and result.absorbed_into == {}
    assert [a, b] == before
    for original in before:
        kept = next(row for row in result.segments if row['id'] == original['id'])
        for key in ('id', 'text', 'start', 'end', 'audio_capture_start', 'audio_capture_end', 'provider_speaker'):
            assert kept[key] == original[key]
        assert capture_window({}, kept['start'], kept['end'], segments=[kept]) == capture_window(
            {}, original['start'], original['end'], segments=[original]
        )
    assert len(result.segments) == 2


@pytest.mark.parametrize('start,end', [(1, 2), (0.5, 2), (0.5, 1), (1.2, 2)])
def test_accepted_union_and_dry_run_preserve_clock_and_inputs(monkeypatch, start, end):
    monkeypatch.setenv('LIVE_CAPTURE_WINDOW_MERGE_UNION', 'true')
    a, b = TranscriptSegment(**segment('a')), TranscriptSegment(**segment('b', start, end))
    for model in (a, b):
        model.audio_source = (
            {'type': 'sync', 'start': 100 + model.start, 'end': 100 + model.end} if start <= 1 else None
        )
        model.capture_merge_proof = CaptureWindowProof('e', model.capture_window_bounds(), (99, 104))
    before = deepcopy((a, b))
    assert can_join_live_audio(a, b)
    assert (a, b) == before
    result = TranscriptSegment.combine_segments([a], [b], preserve_audio_ownership=True)
    (merged,) = result.segments
    assert merged.id == 'a' and result.absorbed_into == {'b': 'a'}
    assert merged.capture_merge_proof.window == (100, 100 + end)
    assert capture_window({}, merged.start, merged.end, segments=[merged.model_dump()]) == (100, 100 + end)


@pytest.mark.parametrize('touch', [False, True])
def test_overlapping_contradictory_proofs_cannot_authorize_join(monkeypatch, touch):
    monkeypatch.setenv('LIVE_CAPTURE_WINDOW_MERGE_UNION', 'true')
    a, b = TranscriptSegment(**segment('a')), TranscriptSegment(**segment('b', 1 if touch else 0.5, 2))
    a.capture_merge_proof = CaptureWindowProof('old', (100, 101), (99, 104))
    b.capture_merge_proof = CaptureWindowProof('new', b.capture_window_bounds(), (99, 104))
    before = deepcopy((a, b))
    assert not can_join_live_audio(a, b)
    assert (a, b) == before
