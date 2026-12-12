"""Live-only whole-fragment ownership checks and bounded transient tail proofs.

No word alignment is available: never split or relocate a timed fragment.
The default/non-live combiner retains its existing normalization policy.
"""

import math
from typing import Any, Optional, Tuple, TYPE_CHECKING

from config.capture_clock import CAPTURE_CLOCK_TOLERANCE_SECONDS
from models.capture_window_proof import CaptureWindowProof

if TYPE_CHECKING:
    from models.transcript_segment import TranscriptSegment


def _sync_source_window(source: Any) -> Optional[Tuple[float, float]]:
    """Absolute ``(start, end)`` of a stored sync provenance marker, or None."""
    if not isinstance(source, dict) or source.get('type') != 'sync':
        return None
    start, end = source.get('start'), source.get('end')
    if (
        isinstance(start, bool)
        or isinstance(end, bool)
        or not isinstance(start, (int, float))
        or not isinstance(end, (int, float))
        or not math.isfinite(start)
        or not math.isfinite(end)
        or start >= end
    ):
        return None
    return float(start), float(end)


def has_audio_evidence(segment: 'TranscriptSegment') -> bool:
    return (
        segment.audio_capture_start is not None
        or segment.audio_capture_end is not None
        or segment.audio_source is not None
        or segment.capture_merge_proof is not None
    )


def can_join_live_audio(a: 'TranscriptSegment', b: 'TranscriptSegment') -> bool:
    """Dry-run the existing union rules, refusing loss and contradictory proofs."""
    left, right = a.capture_merge_proof, b.capture_merge_proof
    if left is not None or right is not None:
        if not (
            left and right and left.matches(a.capture_window_bounds()) and right.matches(b.capture_window_bounds())
        ):
            return False
        if left.union(right) is None:
            return False
    merged = a.model_copy(deep=True)
    merged._merge_audio_capture_window(b)
    merged._merge_audio_source(b)
    if (
        a.audio_capture_start is not None
        or a.audio_capture_end is not None
        or b.audio_capture_start is not None
        or b.audio_capture_end is not None
    ):
        # Same-speaker/lowercase/decided append all emit [a.start, b.end].
        # Coverage proofs establish received audio, not a common display clock.
        # Apply the canonical capture_window duration and offset contract to both
        # atoms AND the actual output extent (including overlap/nested inputs).
        windows = ((a, a.start, a.end), (b, b.start, b.end), (merged, a.start, b.end))
        offsets = []
        for segment, start, end in windows:
            bounds = segment.capture_window_bounds()
            if bounds is None or not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
                return False
            if abs((bounds[1] - bounds[0]) - (end - start)) > CAPTURE_CLOCK_TOLERANCE_SECONDS:
                return False
            offsets.append(bounds[0] - start)
        if max(offsets) - min(offsets) > CAPTURE_CLOCK_TOLERANCE_SECONDS:
            return False
    if a.audio_source is not None or b.audio_source is not None:
        if merged.audio_source is None:
            return False
    return True


def kept_capture_proofs(
    segments: list['TranscriptSegment'],
    result: list[dict],
    capture_proofs: Optional[dict[str, CaptureWindowProof]],
    *,
    behind_tail: bool,
) -> dict[str, CaptureWindowProof]:
    """Proofs for the next merge: the tail's, plus the anchor's when the batch landed behind it."""
    tail_id = result[-1].get('id') if result else None
    kept = {
        str(s.id): s.capture_merge_proof
        for s in segments
        if s.capture_merge_proof is not None and (behind_tail or s.id == tail_id)
    }
    tail_proof = (capture_proofs or {}).get(str(tail_id))
    if behind_tail and tail_proof is not None:
        kept[str(tail_id)] = tail_proof
    return kept
