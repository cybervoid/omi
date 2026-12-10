"""Cold-start budgets at the real resolver's embedding dispatch boundary."""

from types import SimpleNamespace

import httpx
import numpy as np
import pytest

from utils.conversations import speaker_resolution as stage


@pytest.fixture
def dispatch(monkeypatch):
    monkeypatch.delenv('CONVERSATION_SPEAKER_COLD_START_TIMEOUT_SECONDS', raising=False)
    monkeypatch.delenv('CONVERSATION_SPEAKER_RESOLUTION_BUDGET_SECONDS', raising=False)
    clock = SimpleNamespace(value=100.0)
    calls = []
    outcomes = []
    monkeypatch.setattr(stage, 'time', SimpleNamespace(monotonic=lambda: clock.value))
    monkeypatch.setattr(stage, '_started_at', lambda conversation: 1000.0)
    monkeypatch.setattr(stage, '_max_new_embeddings', lambda: 10)
    monkeypatch.setattr(stage, 'pcm_to_wav', lambda pcm, rate: b'synthetic-only')
    monkeypatch.setattr(stage.speaker_evidence, 'capture_energy', lambda *args: None)
    monkeypatch.setattr(stage, 'iter_audio_chunk_pcm', lambda *args, **kwargs: iter([(1000.0, b'\0\0' * (16000 * 30))]))

    def embed(data, *, client, timeout, use_cache=None):
        assert data == b'synthetic-only'
        calls.append(timeout)
        elapsed, error = outcomes.pop(0) if outcomes else (0.1, None)
        clock.value += elapsed
        if error is not None:
            raise error
        return np.ones((1, 256), dtype=np.float32)

    monkeypatch.setattr(stage, 'extract_embedding_from_bytes', embed)

    def run(*, deadline=220.0, count=3, source_inventory=None):
        pending = [SimpleNamespace(id=f's{i}', start=i * 3.0, end=i * 3.0 + 2.0) for i in range(count)]
        cache = {}
        kwargs = {} if source_inventory is None else {'source_inventory': source_inventory}
        result = stage._embed_missing(
            'synthetic',
            SimpleNamespace(id='synthetic'),
            pending,
            cache,
            deadline,
            **kwargs,
            ops=stage._audio_ops(),
        )
        return result, cache

    return SimpleNamespace(run=run, clock=clock, calls=calls, outcomes=outcomes)


def enable(monkeypatch):
    monkeypatch.setenv('CONVERSATION_SPEAKER_COLD_START_TIMEOUT_SECONDS', '90')
    monkeypatch.setenv('CONVERSATION_SPEAKER_RESOLUTION_BUDGET_SECONDS', '120')


def test_shared_defaults_unchanged(dispatch):
    assert stage._budget_seconds() == 45
    assert dispatch.run(count=2)[0] == (2, 'complete')
    assert dispatch.calls == [10, 10]


def test_observed_cold_latency_then_warm_cap(dispatch, monkeypatch):
    enable(monkeypatch)
    assert stage._budget_seconds() == 120
    dispatch.outcomes[:] = [(58.65, None), (1, None)]
    result, cache = dispatch.run(count=2)
    assert result == (2, 'complete') and len(cache) == 2
    assert dispatch.calls == [90, 10]


def test_first_timeout_stops_without_second_dispatch(dispatch, monkeypatch):
    enable(monkeypatch)
    dispatch.outcomes[:] = [(90, httpx.ReadTimeout('synthetic'))]
    result, cache = dispatch.run()
    assert result == (0, 'diarizer_unavailable') and cache == {}
    assert dispatch.calls == [90]


def test_first_ambiguous_transport_failure_does_not_reissue(dispatch, monkeypatch):
    enable(monkeypatch)
    dispatch.outcomes[:] = [(1, httpx.RemoteProtocolError('synthetic'))]
    assert dispatch.run()[0] == (0, 'diarizer_unavailable')
    assert dispatch.calls == [90]


def test_first_nontransport_error_also_consumes_allowance(dispatch, monkeypatch):
    enable(monkeypatch)
    dispatch.outcomes[:] = [(1, ValueError('synthetic'))]
    assert dispatch.run()[0] == (0, 'diarizer_unavailable')
    assert len(dispatch.calls) == 1


def test_late_success_refused_before_cache(dispatch, monkeypatch):
    enable(monkeypatch)
    dispatch.outcomes[:] = [(90.1, None)]
    assert dispatch.run() == ((0, 'budget'), {})
    assert len(dispatch.calls) == 1


@pytest.mark.parametrize('enabled', [False, True])
def test_five_second_advisory_deadline_wins(dispatch, monkeypatch, enabled):
    if enabled:
        enable(monkeypatch)
    dispatch.outcomes[:] = [(1, None)]
    assert dispatch.run(count=1, deadline=105)[0] == (1, 'complete')
    assert dispatch.calls == [5]


def test_no_publication_after_absolute_deadline(dispatch, monkeypatch):
    enable(monkeypatch)
    dispatch.outcomes[:] = [(5.1, None)]
    assert dispatch.run(deadline=105) == ((0, 'budget'), {})
    assert dispatch.calls == [5]


def test_no_request_at_expired_deadline(dispatch, monkeypatch):
    enable(monkeypatch)
    assert dispatch.run(deadline=100) == ((0, 'budget'), {})
    assert dispatch.calls == []


def test_remaining_budget_not_restarted_for_next_clip(dispatch, monkeypatch):
    enable(monkeypatch)
    dispatch.outcomes[:] = [(89, None), (9, None), (21, None)]
    assert dispatch.run(deadline=200)[0] == (2, 'budget')
    assert dispatch.calls == [90, 10, 2]


@pytest.mark.parametrize('raw', ['', 'nan', 'inf', '-inf', 'bad', '0', '-1', '120.01'])
def test_invalid_cold_setting_never_dispatches(dispatch, monkeypatch, raw):
    enable(monkeypatch)
    monkeypatch.setenv('CONVERSATION_SPEAKER_COLD_START_TIMEOUT_SECONDS', raw)
    with pytest.raises(ValueError):
        dispatch.run()
    assert dispatch.calls == []


@pytest.mark.parametrize('raw', ['', 'nan', 'inf', '0', '-1', '181'])
def test_invalid_enabled_pass_budget_never_dispatches(dispatch, monkeypatch, raw):
    enable(monkeypatch)
    monkeypatch.setenv('CONVERSATION_SPEAKER_RESOLUTION_BUDGET_SECONDS', raw)
    with pytest.raises(ValueError):
        dispatch.run()
    assert dispatch.calls == []


def test_unset_policy_preserves_existing_long_budget(dispatch, monkeypatch):
    monkeypatch.setenv('CONVERSATION_SPEAKER_RESOLUTION_BUDGET_SECONDS', '150')
    assert stage._budget_seconds() == 150


@pytest.mark.parametrize('elapsed, expected', [(58.65, (1, 'complete')), (90.1, (0, 'budget'))])
def test_real_helper_bypasses_cache_before_deadline_validation(dispatch, monkeypatch, elapsed, expected):
    from utils.stt import speaker_embedding as helper

    enable(monkeypatch)
    monkeypatch.setattr(stage, 'extract_embedding_from_bytes', helper.extract_embedding_from_bytes)
    monkeypatch.setattr(helper, '_get_api_url', lambda: 'https://synthetic.invalid')
    monkeypatch.setattr(helper, '_get_wav_duration', lambda data: 2.0)

    def forbidden(*args, **kwargs):
        pytest.fail('opt-in bounded dispatch must not read or write the helper cache')

    monkeypatch.setattr(helper, '_cached', forbidden)
    monkeypatch.setattr(helper.embedding_cache, 'put', forbidden)

    def post(client, url, *, files, timeout):
        assert url == 'https://synthetic.invalid/v2/embedding'
        assert files['file'][1] == b'synthetic-only'
        dispatch.calls.append(timeout)
        dispatch.clock.value += elapsed
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: [1.0] * 256)

    monkeypatch.setattr(httpx.Client, 'post', post)
    result, cache = dispatch.run(count=1)
    assert result == expected
    assert len(cache) == expected[0]
    assert dispatch.calls == [90]


@pytest.mark.parametrize('caller_budget, expected', [(None, 220.0), (5.0, 105.0)])
def test_actual_resolver_constructs_configured_or_shorter_deadline(dispatch, monkeypatch, caller_budget, expected):
    from tests.unit.test_conversation_speaker_resolution_stage import _conversation

    enable(monkeypatch)
    monkeypatch.setattr(stage, 'has_batch_authority', lambda segments: False)
    monkeypatch.setattr(stage, 'authoritative_for', lambda uid: False)
    monkeypatch.setattr(stage, 'resolution_enabled', lambda: True)
    monkeypatch.setattr(stage.conversations_db, 'get_manual_speaker_receipt', lambda uid, cid: {})
    monkeypatch.setattr(stage.speaker_evidence, 'begin', lambda conversation: None)
    monkeypatch.setattr(stage.speaker_evidence, 'finish', lambda *args: None)
    deadlines = []
    monkeypatch.setattr(stage, '_resolve', lambda *args, **kwargs: deadlines.append(kwargs['deadline']))
    assert stage.resolve_speakers_for_processing(
        'synthetic', _conversation([0]), budget_seconds=caller_budget, final_pass_runner=lambda *args, **kwargs: None
    )
    assert deadlines == [expected]


def test_long_budget_never_extends_existing_read_custody(dispatch, monkeypatch):
    enable(monkeypatch)
    session = SimpleNamespace(deadline=107.0, in_budget=lambda: False)
    monkeypatch.setattr(stage, 'AudioChunkReadSession', lambda *args: session)
    monkeypatch.setattr(stage, 'per_window_evidence', lambda *args: False)
    assert (
        stage._verified_read_session(
            'synthetic',
            SimpleNamespace(id='synthetic', transcript_segments=[]),
            [],
            [],
            {},
            220,
            ops=stage._audio_ops(),
        )
        is None
    )
    assert session.deadline == 107.0


def test_enabled_source_inventory_still_revalidates_after_embedding(dispatch, monkeypatch):
    import inspect

    if 'source_inventory' not in inspect.signature(stage._embed_missing).parameters:
        pytest.skip('source-inventory integration is deliberately not in the serving overlay')
    enable(monkeypatch)
    boundaries = []

    def revalidate(*, boundary):
        boundaries.append(boundary)
        raise RuntimeError('synthetic_source_changed')

    with pytest.raises(RuntimeError, match='synthetic_source_changed'):
        dispatch.run(count=1, source_inventory=SimpleNamespace(revalidate=revalidate))
    assert boundaries == ['after-embedding']
    assert len(dispatch.calls) == 1


def test_extended_cold_policy_handles_observed_98_second_start(dispatch, monkeypatch):
    monkeypatch.setenv('CONVERSATION_SPEAKER_COLD_START_TIMEOUT_SECONDS', '120')
    monkeypatch.setenv('CONVERSATION_SPEAKER_RESOLUTION_BUDGET_SECONDS', '180')
    assert stage._resolution_budget_policy() == (180, 120)
    dispatch.outcomes[:] = [(98.73, None), (1, None)]
    result, cache = dispatch.run(deadline=280, count=2)
    assert result == (2, 'complete') and len(cache) == 2
    assert dispatch.calls == [120, 10]


@pytest.mark.parametrize('deadline, timeout', [(105, 5), (115, 15), (280, 120)])
def test_extended_cold_wait_still_clamps_to_caller(dispatch, monkeypatch, deadline, timeout):
    monkeypatch.setenv('CONVERSATION_SPEAKER_COLD_START_TIMEOUT_SECONDS', '120')
    monkeypatch.setenv('CONVERSATION_SPEAKER_RESOLUTION_BUDGET_SECONDS', '180')
    assert dispatch.run(count=1, deadline=deadline)[0] == (1, 'complete')
    assert dispatch.calls == [timeout]


@pytest.mark.parametrize(
    'elapsed, error, stop',
    [
        (120, httpx.ReadTimeout('synthetic'), 'diarizer_unavailable'),
        (120.1, None, 'budget'),
    ],
)
def test_extended_first_failure_or_late_vector_never_retries(dispatch, monkeypatch, elapsed, error, stop):
    monkeypatch.setenv('CONVERSATION_SPEAKER_COLD_START_TIMEOUT_SECONDS', '120')
    monkeypatch.setenv('CONVERSATION_SPEAKER_RESOLUTION_BUDGET_SECONDS', '180')
    dispatch.outcomes[:] = [(elapsed, error)]
    assert dispatch.run(deadline=280) == ((0, stop), {})
    assert dispatch.calls == [120]


@pytest.mark.parametrize('caller_budget, expected', [(None, 280), (5, 105), (15, 115)])
def test_extended_actual_resolver_deadline_never_extends_caller(dispatch, monkeypatch, caller_budget, expected):
    from tests.unit.test_conversation_speaker_resolution_stage import _conversation

    monkeypatch.setenv('CONVERSATION_SPEAKER_COLD_START_TIMEOUT_SECONDS', '120')
    monkeypatch.setenv('CONVERSATION_SPEAKER_RESOLUTION_BUDGET_SECONDS', '180')
    monkeypatch.setattr(stage, 'has_batch_authority', lambda segments: False)
    monkeypatch.setattr(stage, 'authoritative_for', lambda uid: False)
    monkeypatch.setattr(stage, 'resolution_enabled', lambda: True)
    monkeypatch.setattr(stage.conversations_db, 'get_manual_speaker_receipt', lambda *a: {})
    monkeypatch.setattr(stage.speaker_evidence, 'begin', lambda *a: None)
    monkeypatch.setattr(stage.speaker_evidence, 'finish', lambda *a: None)
    deadlines = []
    monkeypatch.setattr(stage, '_resolve', lambda *a, **kw: deadlines.append(kw['deadline']))
    stage.resolve_speakers_for_processing(
        'synthetic', _conversation([0]), budget_seconds=caller_budget, final_pass_runner=lambda *a, **kw: None
    )
    assert deadlines == [expected]


@pytest.mark.parametrize('elapsed, expected', [(98.73, (1, 'complete')), (120.1, (0, 'budget'))])
def test_extended_real_helper_timeout_and_cache_isolation(dispatch, monkeypatch, elapsed, expected):
    from utils.stt import speaker_embedding as helper

    monkeypatch.setenv('CONVERSATION_SPEAKER_COLD_START_TIMEOUT_SECONDS', '120')
    monkeypatch.setenv('CONVERSATION_SPEAKER_RESOLUTION_BUDGET_SECONDS', '180')
    monkeypatch.setattr(stage, 'extract_embedding_from_bytes', helper.extract_embedding_from_bytes)
    monkeypatch.setattr(helper, '_get_api_url', lambda: 'https://synthetic.invalid')
    monkeypatch.setattr(helper, '_get_wav_duration', lambda data: 2.0)

    def forbidden(*a, **kw):
        pytest.fail('bounded dispatch must not use helper cache')

    monkeypatch.setattr(helper, '_cached', forbidden)
    monkeypatch.setattr(helper.embedding_cache, 'put', forbidden)

    def post(client, url, *, files, timeout):
        assert url == 'https://synthetic.invalid/v2/embedding'
        dispatch.calls.append(timeout)
        dispatch.clock.value += elapsed
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: [1.0] * 256)

    monkeypatch.setattr(httpx.Client, 'post', post)
    result, cache = dispatch.run(count=1, deadline=280)
    assert result == expected and len(cache) == expected[0]
    assert dispatch.calls == [120]
