"""Malformed containers refuse before native output allocation or raw reads."""

import struct
import time
from types import SimpleNamespace

import pytest

from utils.conversations.speaker_source_decode import decode_bounded
from utils.conversations.speaker_source_inventory import InventoryRefusal
from utils.other import storage


@pytest.fixture
def decode(monkeypatch):
    calls = []
    monkeypatch.setattr(storage, 'decode_opus_to_pcm', lambda *a, **kw: calls.append(a) or b'\x01\x00' * 320)
    for name in ('_get_storage_client', 'pcm_for_projection', 'pcm_for_span', 'read_pack'):
        monkeypatch.setattr(storage, name, lambda *a, **kw: pytest.fail('external raw/storage read'))

    def run(wire, path='1.opus', expected=640):
        return decode_bounded(
            wire,
            key=SimpleNamespace(path=path, uid='synthetic'),
            sample_rate=16000,
            max_pcm_bytes=expected,
            deadline=time.monotonic() + 1,
        )

    return run, calls


def test_valid_container_uses_only_bounded_packet_count(decode):
    run, calls = decode
    assert run(struct.pack('<IIH', 1, 640, 1) + b'x') == b'\x01\x00' * 320
    assert len(calls) == 1


@pytest.mark.parametrize(
    'wire',
    [
        struct.pack('<IIH', 2**32 - 1, 640, 1) + b'x',
        struct.pack('<IIH', 1, 639, 1) + b'x',
        struct.pack('<IIH', 1, 640, 2000) + b'x',
        struct.pack('<IIH', 1, 640, 1) + b'xx',
        struct.pack('<IIH', 1, 640, 0),
    ],
)
def test_malformed_or_amplified_opus_never_reaches_decoder(decode, wire):
    run, calls = decode
    with pytest.raises(InventoryRefusal):
        run(wire)
    assert not calls


def test_odd_pcm_is_not_silently_aligned(decode):
    run, calls = decode
    with pytest.raises(InventoryRefusal):
        run(b'123', path='1.batch.bin', expected=2)


def test_encrypted_bytes_bind_owner_and_decode_once(decode, monkeypatch):
    run, calls = decode
    owners = []
    monkeypatch.setattr(storage.encryption, 'decrypt_audio_file', lambda data, uid: owners.append(uid) or b'\x01\x00')
    assert run(b'cipher', path='1.batch.enc', expected=2) == b'\x01\x00'
    assert owners == ['synthetic'] and not calls
