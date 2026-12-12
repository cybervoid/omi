"""Flag metamorphism through provider adapters, receiver, ticks and StrictFirestore."""

import copy
from collections import Counter
import random
from types import SimpleNamespace

import pytest

from routers.listen.receiver import _RecordingSTTSocket
from routers.listen.stt_callbacks import build_stt_callbacks
from tests.unit.test_audio_timeline_round3 import RATE, T0
from tests.unit.test_capture_window_merge_union_r5 import accept, harness, known, raw, tick
from utils.stt import streaming
from utils.stt.soniox import SafeSonioxSocket

PROVIDERS = ['modulate', 'soniox', 'deepgram']
TITLES = [
    ('We met Capt.', 'Smith at noon.'),
    ('We climbed Mt.', 'Everest last year.'),
    ('Vimos a Dra.', 'García esta mañana.'),
    ('We selected No.', 'V for victory.'),
    ('We met Dr.', 'Smith arrived today.'),
]


def without_windows(rows):
    # Compare every persisted field, including ID, speaker scope, text and timing.
    return [{k: v for k, v in row.items() if k not in ('audio_capture_start', 'audio_capture_end')} for row in rows]


async def adapter(monkeypatch, provider, callback):
    """Actual parser methods; no constructors, clients, sockets or network IO."""
    sid = None

    def emit(segments):
        for i, segment in enumerate(segments):
            segment['id'] = sid if i == 0 else f'{sid}-{i}'
        callback(segments)

    if provider == 'deepgram':
        captured = {}

        async def local_connect(on_message, *args, **kwargs):
            captured['on_message'] = on_message
            return None  # Extract the real callback without a socket/keepalive thread.

        monkeypatch.setattr(streaming, 'connect_to_deepgram_with_backoff', local_connect)
        assert await streaming.process_audio_dg(emit, 'en', RATE, 1) is None
    else:
        cls = SafeSonioxSocket if provider == 'soniox' else streaming.SafeModulateSocket
        parser = object.__new__(cls)
        parser._preseconds = 0
        parser._stream_transcript = emit
        if provider == 'soniox':
            parser._pending_segment = None
        else:
            parser._observe_served = lambda: None
            parser._prev_partial_text = ''
            parser._prev_partial_word_count = 0
            parser._prev_partial_start_ms = 0

    def deliver(segment, interim=False):
        nonlocal sid
        sid = segment['id']
        text, start, end = segment['text'], segment['start'], segment['end']
        speaker = int(segment['speaker'].split('_')[-1])
        if provider == 'soniox':
            parser._handle_tokens(
                [
                    dict(
                        text=text + ' ',
                        start_ms=round(start * 1000),
                        end_ms=round(end * 1000),
                        speaker=speaker + 1,
                        is_final=not interim,
                    )
                ]
            )
        elif provider == 'modulate':
            message = dict(
                text=text, start_ms=round(start * 1000), duration_ms=round((end - start) * 1000), speaker=speaker + 1
            )
            if interim:
                parser._handle_partial_utterance(message)
            else:
                parser._handle_utterance(message)
        else:
            # Deepgram is subscribed with interim_results=False. An empty event
            # still exercises the real callback's no-transcript path; previews
            # never enter its final-only subscription.
            words = [] if interim else [SimpleNamespace(punctuated_word=text, start=start, end=end, speaker=speaker)]
            result = SimpleNamespace(
                channel=SimpleNamespace(alternatives=[SimpleNamespace(transcript='' if interim else text, words=words)])
            )
            captured['on_message'](None, result)

    return deliver


@pytest.mark.parametrize('provider', PROVIDERS)
@pytest.mark.parametrize('known_first', [False, True])
@pytest.mark.parametrize('left,right', TITLES + [('Lost sentence.', 'Next sentence.')])
async def test_mixed_windows_always_retain_audio_owners(monkeypatch, provider, known_first, left, right):
    snapshots = []
    for enabled in (False, True):
        receiver, callback, epoch, sender, processor, store = harness(monkeypatch, enabled, provider)
        receiver.speaker_provider_epoch._connection_scope = 'fixed'
        if known_first:
            accept(receiver, sender, 0, 1.8)
        callback([raw('a', left, 0.1, 1.5)])
        await tick(receiver, processor, store)
        if not known_first:
            accept(receiver, sender, 0, 4)
        callback([raw('b', right, 2, 3.5)])
        snapshots.append(await tick(receiver, processor, store))
    assert snapshots[0] == snapshots[1]
    assert [row['text'] for row in snapshots[1]] == [left, right]
    assert [row['id'] for row in snapshots[1]] == ['a', 'b']
    assert known(snapshots[1]) == 1


@pytest.mark.parametrize('provider', PROVIDERS)
@pytest.mark.parametrize('seed', range(30))
async def test_random_provider_stream_changes_only_proven_windows(monkeypatch, provider, seed):
    histories = []
    proofs = []
    atoms = []
    for enabled in (False, True):
        rng = random.Random(seed)
        receiver, callback, epoch, sender, processor, store = harness(monkeypatch, enabled, provider)
        receiver.speaker_provider_epoch._connection_scope = 'epoch-0'
        deliver = await adapter(monkeypatch, provider, callback)
        history, witnesses, witness_history = [], [], []
        received, atom_history = [], []
        original_update = processor._update_live_conversation

        async def observe_translated(conversation, segments, *args, **kwargs):
            # Translation/allocator projection happens in process_loop, not in
            # receiver.collected. Observe real planner inputs without changing them.
            received.extend(copy.deepcopy(segment.model_dump()) for segment in segments)
            return await original_update(conversation, segments, *args, **kwargs)

        processor._update_live_conversation = observe_translated

        async def commit(segment, preview=True):
            batch = segment if isinstance(segment, list) else [segment]
            if preview:
                for piece in batch:
                    deliver(piece, interim=True)
                    assert not receiver.collected
            for piece in batch:
                deliver(piece)
            for incoming in receiver.collected:
                if incoming.get('_capture_merge_proof'):
                    witnesses.append(incoming['_capture_merge_proof'])
            history.append(copy.deepcopy(await tick(receiver, processor, store)))
            witness_history.append(list(witnesses))
            atom_history.append(copy.deepcopy(received))

        # Force every reviewer title, in both unknown directions, across seeds.
        left, right = TITLES[seed % len(TITLES)]
        if seed % 2:
            accept(receiver, sender, 0, 1.8)
        await commit(raw('a', left, 0.1, 1.5))
        if not seed % 2:
            accept(receiver, sender, 0, 4)
        await commit(raw('b', right, 2, 3.5))

        async def reconnect(index):
            nonlocal callback, epoch, sender, deliver
            offset = receiver.capture_timeline.next_sample / RATE

            class RebaseGate:
                def remap_segments(self, segments):
                    for segment in segments:
                        segment['start'] += offset
                        segment['end'] += offset

            receiver.vad_gate = RebaseGate()
            callback, _, epoch = build_stt_callbacks(receiver)
            receiver.speaker_provider_epoch._connection_scope = f'epoch-{index}'
            sender = _RecordingSTTSocket(SimpleNamespace(send=lambda *a, **k: True), epoch)
            deliver = await adapter(monkeypatch, provider, callback)

        await reconnect(1)
        wall = receiver.capture_timeline.next_sample / RATE
        accept(receiver, sender, wall, 4)
        wall += 4
        # Every stream has a positive-gap known pair with received silence.
        await commit(raw('c', 'Received words.', 0.1, 1.5))
        await commit(raw('d', 'More received words.', 2, 3.5))
        for index in range(16):
            if index == 8:
                await reconnect(2)
            seconds = rng.choice([0.5, 1, 2, 4])
            mode = rng.choice(['accepted', 'accepted', 'failed', 'missing', 'hiatus'])
            wall += seconds + (5 if mode == 'hiatus' else 0)
            first = receiver.capture_timeline.next_sample / RATE
            if mode == 'missing':
                receiver.capture_timeline.accept(b'\0\0' * round(seconds * RATE), T0 + wall, wall)
            else:
                transport = (
                    sender
                    if mode != 'failed'
                    else _RecordingSTTSocket(SimpleNamespace(send=lambda *a, **k: False), epoch)
                )
                accept(receiver, transport, first, seconds, wall_end=wall, success=mode != 'failed')
            tail = (epoch.send_map.last_provider_sample or 0) / RATE
            start = max(0, round(tail - rng.choice([0.4, 0.8, 1.6]), 3))
            end = round(start + rng.choice([0, 0.3, 1.2, 2]), 3)
            text = rng.choice(
                [
                    left,
                    right,
                    'Next sentence.',
                    'continuing words',
                    'J. R. R.',
                    '3.5',
                    'wait...',
                    'omi.me.',
                    'Next .',
                    '下一句话。',
                    'A long unfinished phrase',
                ]
            )
            segment = raw(f'r-{index}', text, start, end, rng.choice(['SPEAKER_00', 'SPEAKER_01']))
            batch = [segment]
            if rng.getrandbits(1):
                batch.append(
                    raw(
                        f'r-{index}-extra',
                        rng.choice(['Smith arrived.', 'More words.', 'next words']),
                        end + 0.1,
                        end + 0.4,
                        segment['speaker'],
                    )
                )
            await commit(batch, preview=bool(rng.getrandbits(1)))
        histories.append(history)
        proofs.append(witness_history)
        atoms.append(atom_history)

    off, on = histories
    assert len(off) == len(on) == 20

    def normal(text):
        return text.strip().replace('  ', ' ').replace(' ,', ',').replace(' .', '.').replace(' ?', '?')

    # A proof-enabled join changes spans and therefore sorted placement among
    # late arrivals. Comparing row order/IDs to the off path is not a valid
    # ownership oracle. Compare each path to its own original received atoms.
    for history, inputs, evidence, enabled in zip(histories, atoms, proofs, (False, True)):
        for rows, received, witnesses in zip(history, inputs, evidence):
            known_atoms = [
                a
                for a in received
                if a.get('audio_capture_start') is not None and a.get('audio_capture_end') is not None
            ]
            assert Counter(
                w for row in rows if 'audio_capture_start' in row for w in normal(row['text']).split()
            ) == Counter(w for atom in known_atoms for w in normal(atom['text']).split()), (provider, seed)
            for atom in known_atoms:
                lo, hi = atom['audio_capture_start'], atom['audio_capture_end']
                owners = [
                    row
                    for row in rows
                    if row.get('audio_capture_start', float('inf'))
                    <= lo
                    < hi
                    <= row.get('audio_capture_end', float('-inf'))
                    and normal(atom['text']) in row['text']
                ]
                assert owners, (provider, seed, atom)
                assert any(
                    row.get('stt_provider') == atom.get('stt_provider')
                    and row.get('speaker_id_scope') == atom.get('speaker_id_scope')
                    for row in owners
                )
            for row in rows:
                if 'audio_capture_start' not in row:
                    continue
                original = next(a for a in known_atoms if a['id'] == row['id'])
                window = (row['audio_capture_start'], row['audio_capture_end'])
                if row['text'] == normal(original['text']):
                    assert window == (original['audio_capture_start'], original['audio_capture_end'])
                elif enabled:
                    assert any(p.accepted_run[0] <= window[0] < window[1] <= p.accepted_run[1] for p in witnesses)
                # Public projections cannot persist the transient union proof.
                assert '_capture_merge_proof' not in row
