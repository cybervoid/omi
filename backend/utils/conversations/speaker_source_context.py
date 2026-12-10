"""Server-only invocation custody; never serialized into a conversation payload."""

from dataclasses import dataclass, field
import time
from typing import Any


def is_source_derived(conversation):
    """Partial V3 markers also select refusal, never legacy derived-ID reads."""
    files = getattr(conversation, 'audio_files', None) or ()
    return bool(
        getattr(conversation, 'v3_derived', False)
        or getattr(conversation, 'recording_pieces', None)
        or getattr(conversation, 'v3_recording_ids', None)
        or any(
            (
                (f.get('recording_id') or f.get('recording_file_id'))
                if isinstance(f, dict)
                else (getattr(f, 'recording_id', None) or getattr(f, 'recording_file_id', None))
            )
            for f in files
        )
    )


class SourceResolutionRefused(RuntimeError):
    """Source authority failed; retain bounded processing retry custody."""

    def __init__(self):
        super().__init__('speaker_source_resolution_refused')


@dataclass
class SourceResolutionContext:
    firestore_client: Any = None
    fence: Any = None
    publish_allowed: bool = True

    # Whole processing custody includes summary generation after embedding.
    # Each metadata/read operation still uses the smaller resolver deadline.
    deadline: float = field(default_factory=lambda: time.monotonic() + 300.0)

    def require_publish_allowed(self):
        """Refusal is a processing failure, not proof of lost lifecycle ownership."""
        if not self.publish_allowed:
            raise SourceResolutionRefused()

    def bind(self, uid, conversation_id, sources):
        from database.speaker_source_fence import DocumentVersion, TranscriptPartVersion, freeze_receipt

        if self.fence is not None:
            raise RuntimeError('source authority already bound')
        self.firestore_client = sources.firestore_client
        self.fence = freeze_receipt(
            uid=uid,
            conversation_id=conversation_id,
            versions=tuple(
                DocumentVersion(cid, bool(snap.exists), snap.update_time) for cid, snap in sources.snapshots.items()
            ),
            transcript_parts=tuple(
                TranscriptPartVersion(pid, snap.update_time)
                for pid, snap in getattr(sources, 'transcript_parts', {}).items()
            ),
            deadline=self.deadline,
            firestore_client=sources.firestore_client,
        )
