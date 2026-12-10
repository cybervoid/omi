"""Decode selected bytes; storage and authorization remain with the caller."""

from typing import Callable, Optional


def decode_encoded_chunk_bytes(
    chunk_data: bytes,
    path: str,
    uid: str,
    sample_rate: int,
    *,
    extension,
    decrypt,
    decode_opus,
    align_frames,
    failure_metric,
    on_failure: Optional[Callable[[str], None]] = None,
) -> bytes | None:
    """Decode already selected encoded bytes without storage or raw-projection reads.

    The caller owns object selection, generation preconditions and I/O budgets.
    This is not an authorization or decoded-duration/coverage proof.
    """
    ext = extension(path)
    encrypted = ext in ('opus.enc', 'enc', 'batch.enc')
    is_opus = ext in ('opus.enc', 'opus')

    failure_result = 'decrypt_error' if encrypted else 'decode_error'
    try:
        raw_data = decrypt(chunk_data, uid) if encrypted else chunk_data
        failure_result = 'decode_error'
        pcm_data = decode_opus(raw_data, sample_rate=sample_rate) if is_opus else raw_data
        del raw_data
        return align_frames(pcm_data, path)
    except Exception:
        if on_failure:
            on_failure('decode_failed')
        failure_metric(failure_result, 'opus' if is_opus else 'pcm16')
        return None
