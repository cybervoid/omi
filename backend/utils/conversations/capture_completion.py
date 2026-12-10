"""Exceptional capture completion owners; preserve canonical transactional custody."""

from datetime import datetime, timedelta
import logging
from typing import Any, Mapping
from config import server_batch
from config.home import home_transcription_deadline_seconds
from database import conversations as conversations_db
from database import conversation_finalization_jobs as jobs_db
from database import conversation_quiet_checks as quiet_checks_db
from utils.conversations.v3 import triggers as v3_triggers
from utils.conversations.terminal_relevance import stamp_terminal_decision
from utils.conversations import terminal_settled
from utils.observability.fallback import record_fallback
from utils.conversations.lifecycle_errors import LifecycleTransitionError

logger = logging.getLogger('utils.conversations.lifecycle')


def complete_orphan_batch_capture(
    transaction: Any,
    conversation_ref: Any,
    current: Mapping[str, Any],
    retained_patch: dict[str, Any],
    *,
    now: datetime,
) -> None:
    """Join a proven orphan's terminal capture to canonical batch registration.

    The operator owns the surrounding transaction's closed-custody, privacy,
    snapshot and job-absence reads. This owner supplies the same relevance and
    Home-pending terminal metadata as normal server-batch finalization, without
    finalization fanout or a second job. Exit: the canonical batch pipeline.
    """
    terminal = {**current, **retained_patch, 'status': 'completed'}
    if (
        current.get('status') != 'in_progress'
        or not server_batch.owned(current)
        or current.get('record_audio_closed') is not True
        or current.get('server_batch_audio_closed') is not True
        or current.get('server_batch_audio_received') is not True
        or current.get('record_upload_sessions')
        or current.get('record_upload_failed')
        or any(current.get(key) for key in ('deleted', 'discarded', 'is_locked', 'finalization_job_id'))
        or not server_batch.has_audio(terminal)
    ):
        raise LifecycleTransitionError('orphan capture completion fenced')
    stamp_terminal_decision(terminal, path='lifecycle_terminal')
    updates = {
        **retained_patch,
        'status': 'completed',
        'relevance_decision': terminal['relevance_decision'],
        'home_transcription_pending_at': now,
        'home_transcription_deadline_at': now + timedelta(seconds=home_transcription_deadline_seconds()),
        **terminal_settled.settle(
            current,
            now=now,
            enabled=terminal_settled.serving(
                jobs_db.uid_from_conversation_path(str(getattr(conversation_ref, 'path', ''))) or ''
            ),
        ),
    }
    transaction.update(conversation_ref, updates)


def complete_raw_quiet_check(job_id: str, generation: int, *, firestore_client: Any = None) -> str:
    """Close only a disconnected nonbatch v3 source, without processing/fanout.

    The transaction also persists the builder's wake obligation. Enqueue is
    best effort after commit; a crash/failure leaves v3_pending for its sweep.
    """

    def completion_updates(row: dict[str, Any], now: datetime) -> dict[str, Any]:
        updates = conversations_db.claim_conversation_status_in_txn(
            row,
            expected_status='in_progress',
            claimed_status='completed',
            extra_updates={'v3_pending': True, 'v3_pending_since': row.get('v3_pending_since') or now},
        )
        if updates is None:
            raise LifecycleTransitionError('raw source close fenced')
        return updates

    result = quiet_checks_db.complete_raw_quiet_check(
        job_id, generation, completion_updates=completion_updates, firestore_client=firestore_client
    )
    if result['status'] == 'raw_completed':
        try:
            v3_triggers.enqueue(result['uid'], source='finalize')
        except Exception:
            record_fallback(
                component='other',
                from_mode='dispatch',
                to_mode='sweeper',
                reason='enqueue_failed',
                outcome='degraded',
                log=logger,
            )
            logger.warning('v3 raw completion wake deferred to durable sweep')
    return result['status']
