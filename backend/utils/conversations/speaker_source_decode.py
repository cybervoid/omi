"""Bound encoded-only decoding before allocating Opus output.

The generic decoder trims format-defined final-frame padding. It must never
silently normalize an odd PCM object or use an unbounded packet-count header.
"""

from utils.other import storage
from utils.other.encoded_audio import decode_encoded_chunk_bytes
import struct
import time

from utils.conversations.speaker_source_inventory import InventoryRefusal


def decode_bounded(data, *, key, sample_rate, max_pcm_bytes, deadline):
    def check(condition):
        if time.monotonic() >= deadline or not condition:
            raise InventoryRefusal('bounded_decode_refused')

    check(type(data) is bytes and sample_rate == 16000 and max_pcm_bytes > 0)
    path = key.path
    ext = storage._get_extension_for_path(path)
    if ext in ('opus.enc', 'enc', 'batch.enc'):
        data = storage.encryption.decrypt_audio_file(data, key.uid)
        path = path[:-4] + ('.bin' if ext in ('enc', 'batch.enc') else '')
    check(len(data) > 0)
    if ext in ('opus', 'opus.enc'):
        check(len(data) >= 8)
        packets, original = struct.unpack_from('<II', data)
        frame_bytes = sample_rate * 20 // 1000 * 2
        check(original == max_pcm_bytes and 0 < packets <= (max_pcm_bytes + frame_bytes - 1) // frame_bytes)
        check(packets * frame_bytes >= original)
        offset = 8
        for _ in range(packets):
            check(offset + 2 <= len(data))
            size = struct.unpack_from('<H', data, offset)[0]
            offset += 2
            check(0 < size <= 1275 and offset + size <= len(data))
            offset += size
        check(offset == len(data))
    else:
        check(len(data) == max_pcm_bytes and len(data) % 2 == 0)
    result = decode_encoded_chunk_bytes(
        data,
        path,
        key.uid,
        sample_rate,
        extension=storage._get_extension_for_path,
        decrypt=storage.encryption.decrypt_audio_file,
        decode_opus=storage.decode_opus_to_pcm,
        align_frames=storage.align_pcm16_frames,
        failure_metric=storage.log_failure,
    )
    check(type(result) is bytes and len(result) == max_pcm_bytes)
    return result
