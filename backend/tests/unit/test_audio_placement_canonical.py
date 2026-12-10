"""Declared file-clock arithmetic; actual strict source authority, no PCM or providers."""

import math
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import localcontext
from fractions import Fraction

import pytest

from utils.conversations.audio_placement import locate
from utils.conversations.speaker_source_inventory import (
    DocumentSnapshot,
    InventoryRefusal,
    Limits,
    ListingPage,
    MetadataBudget,
    SpeakerSourceInventory,
)
from utils.other.playback_identity import resolve_sources, source_fingerprint

ORIGIN = 1773478806.584
CAP = 1773478833.8
BASE = datetime(2026, 3, 14, 9, tzinfo=timezone.utc)


def conversation(origin=ORIGIN, end=27.216, scope='final:batch:fixture'):
    return {
        'started_at': origin,
        'transcript_segments': [{'id': 's', 'start': 25.296, 'end': end, 'speaker_id_scope': scope}],
    }


def inventory(mutate=lambda owner, source: None):
    chunk = {
        'bucket': 'synthetic',
        'path': 'fixture/object',
        'generation': 1,
        'timestamp': BASE.timestamp(),
        'size': 32,
        'crc32c': 'fixture',
        'is_batch': True,
        'span': {'start': BASE.timestamp(), 'samples': 555424, 'sample_rate': 16000},
    }
    file = {
        'id': 'file',
        'duration': 34.714,
        'chunk_timestamps': [BASE.timestamp()],
        'source_fingerprint': source_fingerprint([chunk]),
    }
    owner = {
        'id': 'derived',
        'audio_files': [dict(file, id='alias', recording_id='source', recording_file_id='file')],
        'recording_pieces': [{'recording_id': 'source', 'audio_file_id': 'file', 'start': 6.584, 'end': 33.8}],
    }
    source = {
        'id': 'source',
        'recording': True,
        'audio_files': [file],
        'v3_manual_end': True,
        'claims': [
            {
                'conversation_id': 'derived',
                'start': BASE + timedelta(seconds=6.584),
                'end': BASE + timedelta(seconds=33.8),
            }
        ],
    }
    mutate(owner, source)
    docs = {'derived': owner, 'source': source}
    return SpeakerSourceInventory(
        uid='owner',
        conversation_id='derived',
        budget=MetadataBudget(
            30,
            Limits(
                aliases=8,
                pieces=8,
                sources=2,
                documents=16,
                batch_size=8,
                listing_pages=4,
                page_size=512,
                inspected_objects=1024,
            ),
            lambda: 0,
        ),
        read_documents=lambda uid, ids, deadline: {k: DocumentSnapshot('v1', deepcopy(docs[k])) for k in ids},
        list_page=lambda *args: ListingPage((deepcopy(chunk),)),
        resolve_sources=resolve_sources,
        playback_origin=lambda *args: BASE,
        primary_bucket='synthetic',
        allowed_buckets={'synthetic'},
        enabled_stores={'sync', 'batch'},
    ).prepare()


@pytest.mark.parametrize(
    'origin',
    [
        ORIGIN,
        datetime(2026, 3, 14, 9, 0, 6, 584000, tzinfo=timezone.utc),
        datetime(2026, 3, 14, 9, 0, 6, 584000),
        '2026-03-14T09:00:06.584Z',
        '2026-03-14T10:00:06.584+01:00',
    ],
)
def test_s11_declared_endpoint_authorized_by_real_inventory(origin):
    placed = locate(conversation(origin), 25.296, 27.216)
    assert placed.reason == 'sync'
    assert placed.window == (1773478831.88, CAP)
    inv = inventory()
    assert inv.routes[0].intervals == ((ORIGIN, CAP),)
    assert inv.authorize_window('s', placed.window, store='batch').window == placed.window


def test_decimal_context_cannot_change_file_clock_coordinates():
    with localcontext() as context:
        context.prec = 2
        assert locate(conversation(), 25.296, 27.216).window == (1773478831.88, CAP)


@pytest.mark.parametrize(
    'end',
    [
        float(Fraction(str(math.nextafter(CAP, math.inf))) - Fraction(str(ORIGIN))),
        27.2160625,
    ],
)
def test_actual_epoch_ulp_and_real_sample_overrun_still_refuse(end):
    placed = locate(conversation(end=end), 25.296, end)
    assert placed.window[1] > CAP
    with pytest.raises(InventoryRefusal, match='outside_authorized_intervals'):
        inventory().authorize_window('s', placed.window, store='batch')


@pytest.mark.parametrize(
    'mutate',
    [
        lambda o, s: o['audio_files'][0].update(recording_file_id='wrong'),
        lambda o, s: o['audio_files'][0].update(source_fingerprint='wrong'),
        lambda o, s: s['claims'][0].update(end=BASE + timedelta(seconds=33.799)),
        lambda o, s: o['recording_pieces'][0].update(end=33.799),
        lambda o, s: s.update(deleted=True),
        lambda o, s: o.update(
            deleted_spans=[{'start': BASE + timedelta(seconds=33.799), 'end': BASE + timedelta(seconds=33.8)}]
        ),
    ],
)
def test_real_alias_fingerprint_claim_manual_piece_and_deletion_guards(mutate):
    placed = locate(conversation(), 25.296, 27.216)
    with pytest.raises(InventoryRefusal):
        inventory(mutate).authorize_window('s', placed.window, store='batch')


def test_wrong_store_still_refuses_canonical_window():
    with pytest.raises(InventoryRefusal):
        inventory().authorize_window('s', locate(conversation(), 25.296, 27.216).window, store='sync')


def test_arbitrary_clock_is_not_repaired_or_trusted():
    assert locate(conversation(scope='live:fixture'), 25.296, 27.216).reason == 'untrusted_clock'


def test_fractional_offsets_are_not_rounded_to_microseconds_or_samples():
    placed = locate(
        conversation(0),
        0.0000000123,
        0.0000000456,
        segments=[{'start': 0, 'end': 1, 'speaker_id_scope': 'sync:fixture'}],
    )
    assert placed.window == (0.0000000123, 0.0000000456)


def test_datetime_origin_uses_exact_declared_microseconds_before_epoch_conversion():
    dt = datetime(2026, 3, 14, 9, 0, 6, 584001, tzinfo=timezone.utc)
    assert locate(conversation(dt), 25.296, 27.216).window[1] == float(Fraction('1773478833.800001'))
