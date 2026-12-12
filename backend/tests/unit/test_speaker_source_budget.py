"""Real helper/SDK fakes/reader, synthetic PCM only; no external IO."""

from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
import time
from types import SimpleNamespace

import pytest

from config import batch_conversation_speakers, refactor_modes
from utils.conversations import speaker_sync_store
from database.audio_chunk_metadata import audio_chunk_entry
from models.conversation import Conversation
from tests.unit import test_speaker_source_adapter as fixtures
from tests.unit.test_speaker_source_integration import synthetic
from utils.conversations import speaker_source_budget as policy
from utils.conversations import speaker_source_adapter as adapter
from utils.conversations import speaker_source_decode as decoder
from utils.conversations import speaker_source_integration as integration
from utils.conversations import speaker_resolution as stage
from utils.conversations.audio_placement import AudioPlacement
from utils.conversations.speaker_source_context import SourceResolutionContext
from utils.conversations.speaker_source_inventory import InventoryRefusal
from utils.other.playback_identity import source_fingerprint


@pytest.fixture
def sdk(monkeypatch):
    f = fixtures.SpeakerSourceAdapterTests()
    f.setUp()
    monkeypatch.setattr(decoder, 'decode_bounded', lambda wire, **kw: bytes(kw['max_pcm_bytes']))
    try:
        yield f
    finally:
        f.doCleanups()


def plan(f, monkeypatch, snapshots=7, windows=34):
    owner = f.firestore.documents['destination']
    original = deepcopy(f.firestore.documents['source']['audio_files'][0])
    owner['audio_files'], owner['recording_pieces'] = [], []
    pages = {}
    for i in range(snapshots - 1):
        rid = 'source' if i == 0 else f'source-{i}'
        count = windows if i == 0 else 1
        offset = 0 if i == 0 else windows + 2 + i
        blobs = []
        for j in range(count):
            blob = fixtures.blob(
                'primary',
                path=f'chunks/owner/{rid}/{fixtures.STAMP + offset + j}.opus',
                stamp=fixtures.STAMP + offset + j,
            )
            blob.metadata['v2_samples'] = '16000'
            blobs.append(blob)
        entries = [audio_chunk_entry(b, source_identity=True, primary_bucket='primary') for b in blobs]
        file = dict(
            original,
            conversation_id=rid,
            started_at=fixtures.BASE + timedelta(seconds=offset),
            duration=count,
            chunk_timestamps=[e['timestamp'] for e in entries],
            source_fingerprint=source_fingerprint(entries),
        )
        owner['audio_files'].append(
            dict(file, id=f'alias-{i}', conversation_id='destination', recording_id=rid, recording_file_id='original')
        )
        owner['recording_pieces'].append(dict(recording_id=rid, audio_file_id='original', start=0, end=count))
        f.firestore.documents[rid] = dict(
            id=rid,
            recording=True,
            audio_files=[file],
            claims=[
                dict(
                    conversation_id='destination',
                    start=fixtures.BASE + timedelta(seconds=offset),
                    end=fixtures.BASE + timedelta(seconds=offset + count),
                )
            ],
        )
        f.firestore.revisions[rid] = f.firestore.revisions['destination']
        pages[f'chunks/owner/{rid}/'] = blobs
    monkeypatch.setattr(
        fixtures.FakeBucket,
        'list_blobs',
        lambda self, **kw: fixtures.FakePageIterator(pages[kw['prefix']] if self.name == 'primary' else [], None),
    )
    f.conversation = Conversation(
        **{**owner, 'transcript_segments': [s.model_dump() for s in f.conversation.transcript_segments]}
    )
    sources = f.prepare()
    pending = [SimpleNamespace(id=f'w-{j}', speaker_id_scope='sync:piece') for j in range(windows)]
    placements = {
        s.id: AudioPlacement((fixtures.STAMP + j, fixtures.STAMP + j + 1), 'sync') for j, s in enumerate(pending)
    }
    authorities = integration.authorize_placements(sources.inventory, placements, pending)
    assert len(authorities) == windows
    assert len(sources.snapshots) == snapshots
    return sources, pending, authorities


@pytest.mark.parametrize('snapshots,windows,total', [(7, 34, 1925), (9, 34, 2475)])
def test_real_sdk_reader_exact_plan_and_terminals(sdk, monkeypatch, snapshots, windows, total):
    sources, pending, authorities = plan(sdk, monkeypatch, snapshots, windows)
    budget = sources.inventory.budget
    initial_limits = adapter._LIMITS
    assert budget.documents == snapshots and budget.limits.documents == 256
    clips = integration.make_reader(sources, deadline=budget.deadline, authorities=authorities, pending=pending)
    assert budget.limits.documents == total
    for segment in pending:
        assert clips.ready(segment)
        pcm, _ = clips(segment)
        assert len(pcm) == 32000
        sources.inventory.revalidate(boundary='after-embedding')
    assert budget.documents == total - 2 * snapshots
    clips.close()
    sources.inventory.revalidate(boundary='before-grouping')
    sources.inventory.revalidate(boundary='before-projection')
    assert budget.documents == total
    assert adapter._LIMITS is initial_limits and initial_limits.documents == 256
    assert len(sdk.storage.downloads) == windows
    assert all(options['retry'] is None for _, options in sdk.firestore.calls)


def test_old_policy_negative_control(sdk, monkeypatch):
    sources, pending, authorities = plan(sdk, monkeypatch)
    clips = integration.make_reader(sources, deadline=sources.inventory.budget.deadline, authorities=authorities)
    successes = 0
    for segment in pending:
        if not clips.ready(segment):
            break
        clips(segment)
        sources.inventory.revalidate(boundary='after-embedding')
        successes += 1
    assert successes == 4 and sources.inventory.budget.documents == 231
    clips.close()
    sources.inventory.revalidate(boundary='before-grouping')
    sources.inventory.revalidate(boundary='before-projection')


@pytest.mark.parametrize('kind', ['empty', 'repeat', 'duplicate', 'foreign', 'changed_id', 'too_many', 'deadline'])
def test_setup_refuses_invalid_and_cannot_refill(sdk, monkeypatch, kind):
    sources, pending, authorities = plan(sdk, monkeypatch)
    budget = sources.inventory.budget
    spent = budget.documents
    if kind == 'empty':
        policy.install_document_allowance(sources, authorities, [])
        assert budget.documents == spent and budget.limits.documents == 256
        return
    if kind == 'repeat':
        policy.install_document_allowance(sources, authorities, pending)
        budget.charge('documents', 1)
        spent += 1
    elif kind == 'duplicate':
        pending.append(pending[0])
    elif kind == 'foreign':
        authorities[pending[-1].id] = replace(authorities[pending[-1].id])
    elif kind == 'changed_id':
        authorities[pending[-1].id] = authorities[pending[0].id]
    elif kind == 'too_many':
        pending = [SimpleNamespace(id=str(i)) for i in range(1501)]
    else:
        budget.deadline = 0
    with pytest.raises(InventoryRefusal):
        policy.install_document_allowance(sources, authorities, pending)
    assert budget.documents == spent


def test_spent_retained_and_ceiling_bounded_metadata_work(sdk, monkeypatch):
    sources, pending, authorities = plan(sdk, monkeypatch)
    budget = sources.inventory.budget
    budget.charge('documents', 100)
    policy.install_document_allowance(sources, authorities, pending)
    assert budget.documents == 107 and budget.limits.documents == 2025
    # A fresh invocation with deliberately tiny planning-work bound conservatively clamps.
    sources, pending, authorities = plan(sdk, monkeypatch)
    monkeypatch.setattr(policy, 'MAX_PLAN_OBJECT_VISITS', 1)
    policy.install_document_allowance(sources, authorities, pending)
    assert sources.inventory.budget.limits.documents == 16384


def test_saturated_plan_still_checks_last_binding(sdk, monkeypatch):
    sources, pending, authorities = plan(sdk, monkeypatch)
    monkeypatch.setattr(policy, 'MAX_PLAN_OBJECT_VISITS', 1)
    authorities[pending[-1].id] = replace(authorities[pending[-1].id])
    with pytest.raises(InventoryRefusal, match='unbound_authority'):
        policy.install_document_allowance(sources, authorities, pending)
    assert sources.inventory.budget.limits.documents == 256


def test_mutation_still_charges_then_revokes(sdk, monkeypatch):
    sources, pending, authorities = plan(sdk, monkeypatch)
    budget = sources.inventory.budget
    clips = integration.make_reader(sources, deadline=budget.deadline, authorities=authorities, pending=pending)
    clips(pending[0])
    sources.inventory.revalidate(boundary='after-embedding')
    spent = budget.documents
    sdk.firestore.documents['source']['deleted'] = True
    with pytest.raises(InventoryRefusal, match='authority_changed'):
        clips(pending[1])
    assert budget.documents == spent + 7
    assert len(sdk.storage.downloads) == 1


def test_resolver_passes_actual_filtered_pending(synthetic, monkeypatch):
    f, calls = synthetic
    original = integration.make_reader
    observed = []
    authorized = []
    original_authorize = integration.authorize_placements

    def observe_authorize(inventory, placements, segments):
        result = original_authorize(inventory, placements, segments)
        authorized.append(set(result))
        return result

    def observe(sources, **kwargs):
        observed.extend(s.id for s in kwargs['pending'])
        return original(sources, **kwargs)

    monkeypatch.setattr(integration, 'make_reader', observe)
    monkeypatch.setattr(integration, 'authorize_placements', observe_authorize)
    stage._resolve(
        'owner',
        f.conversation,
        receipt={},
        deadline=time.monotonic() + 10,
        source_context=SourceResolutionContext(firestore_client=f.firestore),
        allow_owner_audio_repair=False,
    )
    assert observed == ['s'] and len(calls) == 1
    assert authorized == [{'s'}]


def test_multiobject_and_cached_incidence_accounting(sdk, monkeypatch):
    sources, _, _ = plan(sdk, monkeypatch, windows=2)
    pending = [SimpleNamespace(id=sid, speaker_id_scope='sync:piece') for sid in ('a', 'b')]
    placements = {s.id: AudioPlacement((fixtures.STAMP, fixtures.STAMP + 2), 'sync') for s in pending}
    authorities = integration.authorize_placements(sources.inventory, placements, pending)
    budget = sources.inventory.budget
    clips = integration.make_reader(sources, deadline=budget.deadline, authorities=authorities, pending=pending)
    assert budget.limits.documents == 256  # max(256, 7 + 7*(8+16+2))
    for segment in pending:
        assert clips.ready(segment)
        clips(segment)
        sources.inventory.revalidate(boundary='after-embedding')
    # First two-object clip=12 refreshes, cached two-object clip=8; never refund spent reads.
    assert budget.documents == 7 + 7 * (12 + 8)
    assert len(sdk.storage.downloads) == 2
    clips.close()
    sources.inventory.revalidate(boundary='before-grouping')
    sources.inventory.revalidate(boundary='before-projection')


def test_large_native_valid_plan_clamps_not_unbounded(sdk, monkeypatch):
    sources, pending, authorities = plan(sdk, monkeypatch, windows=1)
    extra = [SimpleNamespace(id=str(i)) for i in range(1499)]
    authorities.update(
        {
            s.id: sources.inventory.authorize_window(s.id, (fixtures.STAMP, fixtures.STAMP + 1), store='sync')
            for s in extra
        }
    )
    pending.extend(extra)
    policy.install_document_allowance(sources, authorities, pending)
    assert sources.inventory.budget.limits.documents == 16384


def test_saturated_plan_still_bounds_pending_count(sdk, monkeypatch):
    sources, pending, authorities = plan(sdk, monkeypatch, windows=1)
    sources.inventory.budget.limits = replace(sources.inventory.budget.limits, authorities=1)
    monkeypatch.setattr(policy, 'MAX_PLAN_OBJECT_VISITS', 1)
    pending.append(SimpleNamespace(id='second'))
    with pytest.raises(InventoryRefusal, match='invalid_document_plan_work'):
        policy.install_document_allowance(sources, authorities, pending)


def test_old_256_mutation_kills_new_positive_case(sdk, monkeypatch):
    monkeypatch.setattr(policy, 'DOCUMENT_CEILING', 256)
    with pytest.raises(AssertionError):
        test_real_sdk_reader_exact_plan_and_terminals(sdk, monkeypatch, 7, 34, 1925)


@pytest.mark.parametrize('snapshots,total', [(7, 6797), (9, 8739)])
def test_121_window_plan_bound_and_sample_reads(sdk, monkeypatch, snapshots, total):
    # Full 121 fresh-object runs passed their semantic assertions but exceeded
    # the unchanged 1s CPU guard. Bound the plan and sample distinct windows here;
    # full 34-window sequences above retain end-to-end exact accounting.
    sources, pending, authorities = plan(sdk, monkeypatch, snapshots, 121)
    budget = sources.inventory.budget
    clips = integration.make_reader(sources, deadline=budget.deadline, authorities=authorities, pending=pending)
    assert budget.limits.documents == total <= policy.DOCUMENT_CEILING
    for segment in (pending[0], pending[60], pending[-1]):
        assert clips.ready(segment)
        clips(segment)
        sources.inventory.revalidate(boundary='after-embedding')
    assert budget.documents == snapshots * (1 + 8 * 3)
    clips.close()
    sources.inventory.revalidate(boundary='before-grouping')
    sources.inventory.revalidate(boundary='before-projection')
    assert budget.documents == snapshots * (1 + 8 * 3 + 2)


@pytest.mark.parametrize('headroom,allowed', [(70, True), (69, False)])
def test_exact_document_admission_and_terminal_headroom(sdk, monkeypatch, headroom, allowed):
    sources, pending, authorities = plan(sdk, monkeypatch)
    budget = sources.inventory.budget
    clips = integration.make_reader(sources, deadline=budget.deadline, authorities=authorities, pending=pending)
    budget.documents = budget.limits.documents - headroom  # Simulate last native clip's spent counter.
    before = len(sdk.firestore.calls)
    assert clips.ready(pending[-1]) is allowed
    assert len(sdk.firestore.calls) == before
    if allowed:
        clips(pending[-1])
        sources.inventory.revalidate(boundary='after-embedding')
    clips.close()
    sources.inventory.revalidate(boundary='before-grouping')
    sources.inventory.revalidate(boundary='before-projection')
    assert budget.documents <= budget.limits.documents


def test_selection_uses_current_integration_bounds_for_plan_and_ready(sdk, monkeypatch):
    sources, pending, authorities = plan(sdk, monkeypatch)
    original_bounds = integration.chunk_actual_bounds
    seen = []

    def observe_bounds(metadata):
        seen.append(metadata)
        return original_bounds(metadata)  # Real metadata and overlap; no fabricated selections.

    monkeypatch.setattr(integration, 'chunk_actual_bounds', observe_bounds)
    before_reads = len(sdk.firestore.calls)
    clips = integration.make_reader(
        sources, deadline=sources.inventory.budget.deadline, authorities=authorities, pending=pending
    )
    assert sources.inventory.budget.limits.documents == 1925
    assert len(seen) == 34 * 34
    planned = len(seen)
    assert clips.ready(pending[0])
    assert len(seen) == planned + 34
    assert len(sdk.firestore.calls) == before_reads and not sdk.storage.downloads
    assert all(metadata['span']['samples'] == 16000 for metadata in seen)
    clips.close()


def test_authorization_uses_current_config_owner_attributes(sdk, monkeypatch):
    sources, pending, _ = plan(sdk, monkeypatch, windows=1)
    segment = pending[0]
    segment.speaker_id_scope = 'synthetic-batch:piece'
    segment.provider_speaker = {'scope': 'final:batch:piece', 'timing_store': 'sync'}
    monkeypatch.setattr(batch_conversation_speakers, 'BATCH_CONVERSATION_SCOPE', 'synthetic-batch:')
    monkeypatch.setattr(speaker_sync_store, 'SPEAKER_BATCH_STORE_ENV', 'SYNTHETIC_BATCH_FLAG')
    original_default = refactor_modes.default_on
    checked = []

    def observe_default(name):
        checked.append(name)
        return True if name == 'SYNTHETIC_BATCH_FLAG' else original_default(name)

    monkeypatch.setattr(refactor_modes, 'default_on', observe_default)
    result = integration.authorize_placements(
        sources.inventory,
        {segment.id: AudioPlacement((fixtures.STAMP, fixtures.STAMP + 1), 'sync')},
        pending,
    )
    assert set(result) == {segment.id}
    assert checked == ['SYNTHETIC_BATCH_FLAG']
