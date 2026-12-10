"""Fixture-integrity tests for the scoped completion/import protocols."""

import pytest
from google.api_core.exceptions import Aborted, DeadlineExceeded, ResourceExhausted, ServiceUnavailable
from tests.unit.fixtures.integration_contract_fakes import MarkerAuthority, fixture_firestore_failure_reason


@pytest.mark.parametrize(
    'error,reason',
    [
        (Aborted('private synthetic detail'), 'contention'),
        (DeadlineExceeded('private synthetic detail'), 'deadline_exceeded'),
        (ServiceUnavailable('private synthetic detail'), 'unavailable'),
        (ResourceExhausted('private synthetic detail'), 'resource_exhausted'),
        (RuntimeError('private synthetic detail'), 'other'),
    ],
)
def test_fake_client_classifier_preserves_bounded_protocol(error, reason):
    assert fixture_firestore_failure_reason(error) == reason
    assert 'private' not in fixture_firestore_failure_reason(error)


def test_marker_fixture_cannot_cross_owner_plane_or_read_after_write():
    client = object()
    marker = MarkerAuthority('synthetic-owner', client)
    assert marker.resolve('synthetic-owner', firestore_client=client) is marker
    with pytest.raises(AssertionError, match='owner mismatch'):
        marker.resolve('another', firestore_client=client)
    with pytest.raises(AssertionError, match='plane mismatch'):
        marker.resolve('synthetic-owner', firestore_client=object())

    class Transaction:
        marker_write_started = True

    with pytest.raises(AssertionError, match='after staged write'):
        marker.get(transaction=Transaction())
