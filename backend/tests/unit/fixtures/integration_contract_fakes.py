"""Narrow typed protocols for local completion/import integration fixtures.

No production policy is replaced: the actual deletion-marker policy consumes
these snapshots. The resolver binds both owner and exact writer-client plane.
"""

from copy import deepcopy
from dataclasses import dataclass, field

from google.api_core.exceptions import Aborted, DeadlineExceeded, ResourceExhausted, ServiceUnavailable


@dataclass(frozen=True)
class MarkerSnapshot:
    data: dict | None

    @property
    def exists(self):
        return self.data is not None

    def to_dict(self):
        return deepcopy(self.data)


@dataclass
class MarkerAuthority:
    uid: str
    client: object
    data: dict | None = None
    reads: list = field(default_factory=list)

    @property
    def path(self):
        return f'account_deletions/{self.uid}'

    def resolve(self, uid, *, firestore_client=None):
        assert uid == self.uid, 'fixture marker owner mismatch'
        assert firestore_client is self.client, 'fixture marker writer plane mismatch'
        return self

    def get(self, *, transaction):
        assert transaction is not None, 'marker must join the writer transaction'
        assert not getattr(transaction, 'marker_write_started', False), 'marker read after staged write'
        self.reads.append(transaction)
        return MarkerSnapshot(deepcopy(self.data))


def bind_marker(monkeypatch, module, client, uid, data=None):
    authority = MarkerAuthority(uid, client, deepcopy(data))
    monkeypatch.setattr(module, 'account_deletion_document', authority.resolve)
    return authority


def fixture_firestore_failure_reason(error: BaseException) -> str:
    """Bounded classifier protocol for transport-free fake clients.

    These harnesses do not exercise SDK size/expired-transaction retries.
    Common synthetic API errors preserve the actual client's closed tokens;
    never return customer exception text or an authorization decision.
    """
    if isinstance(error, Aborted):
        return 'contention'
    if isinstance(error, DeadlineExceeded):
        return 'deadline_exceeded'
    if isinstance(error, ServiceUnavailable):
        return 'unavailable'
    if isinstance(error, ResourceExhausted):
        return 'resource_exhausted'
    if type(error) is ValueError and str(error).lower().startswith('failed to commit transaction'):
        return 'contention'
    return 'other'
