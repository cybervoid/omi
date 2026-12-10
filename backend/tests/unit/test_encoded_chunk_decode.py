"""Encoded-only decoding cannot escape a generation-pinned reader's I/O budget."""

from utils.other.encoded_audio import decode_encoded_chunk_bytes
import pytest
from utils.other import storage


@pytest.fixture(autouse=True)
def forbid_reads(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('encoded decode attempted external I/O')

    for name in ('_get_storage_client', 'pcm_for_projection', 'pcm_for_span', 'read_pack'):
        monkeypatch.setattr(storage, name, forbidden)


def test_pcm_bytes_are_decoded_without_fetch_or_raw_projection():
    pcm = b'\x01\x00' * 16
    assert (
        decode_encoded_chunk_bytes(
            pcm,
            'chunks/synthetic/source/1.batch.bin',
            'synthetic',
            16000,
            extension=storage._get_extension_for_path,
            decrypt=storage.encryption.decrypt_audio_file,
            decode_opus=storage.decode_opus_to_pcm,
            align_frames=storage.align_pcm16_frames,
            failure_metric=storage.log_failure,
        )
        == pcm
    )


def test_opus_uses_only_supplied_bytes(monkeypatch):
    calls = []

    def decode(data, *, sample_rate):
        calls.append((data, sample_rate))
        return b'\x03\x00' * 8

    monkeypatch.setattr(storage, 'decode_opus_to_pcm', decode)
    assert (
        decode_encoded_chunk_bytes(
            b'fake-opus',
            '1.opus',
            'synthetic',
            16000,
            extension=storage._get_extension_for_path,
            decrypt=storage.encryption.decrypt_audio_file,
            decode_opus=storage.decode_opus_to_pcm,
            align_frames=storage.align_pcm16_frames,
            failure_metric=storage.log_failure,
        )
        == b'\x03\x00' * 8
    )
    assert calls == [(b'fake-opus', 16000)]


def test_encrypted_bytes_use_authenticated_owner(monkeypatch):
    calls = []

    def decrypt(data, uid):
        calls.append((data, uid))
        return b'\x05\x00' * 4

    monkeypatch.setattr(storage.encryption, 'decrypt_audio_file', decrypt)
    assert (
        decode_encoded_chunk_bytes(
            b'ciphertext',
            '1.batch.enc',
            'synthetic',
            16000,
            extension=storage._get_extension_for_path,
            decrypt=storage.encryption.decrypt_audio_file,
            decode_opus=storage.decode_opus_to_pcm,
            align_frames=storage.align_pcm16_frames,
            failure_metric=storage.log_failure,
        )
        == b'\x05\x00' * 4
    )
    assert calls == [(b'ciphertext', 'synthetic')]


def test_decrypt_failure_keeps_existing_refusal(monkeypatch):
    def bad_decrypt(*args):
        raise ValueError('synthetic invalid ciphertext')

    monkeypatch.setattr(storage.encryption, 'decrypt_audio_file', bad_decrypt)
    reasons = []
    assert (
        decode_encoded_chunk_bytes(
            b'bad',
            '1.batch.enc',
            'synthetic',
            16000,
            on_failure=reasons.append,
            extension=storage._get_extension_for_path,
            decrypt=storage.encryption.decrypt_audio_file,
            decode_opus=storage.decode_opus_to_pcm,
            align_frames=storage.align_pcm16_frames,
            failure_metric=storage.log_failure,
        )
        is None
    )
    assert reasons == ['decode_failed']
