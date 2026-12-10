"""Live bindings and refusal semantics across the extracted ownership boundaries."""

import ast
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
import pytest
from database import conversations
from utils.conversations import lifecycle, capture_completion
from utils.conversations import speaker_resolution as stage
from utils.conversations.processing_publication import bind_publication
from utils.other import storage
from utils.stt import streaming
from config.stt_provider_policy import SELFHOST_DEEPGRAM_ENV


@pytest.mark.parametrize(
    'capture,smart',
    [(None, None), (('group', 7, 'reservation'), None), (None, 'smart'), (('group', 7, 'reservation'), 'smart')],
)
def test_publication_fences_keep_invocation_context(capture, smart):
    calls = []
    context, publish = bind_publication(lambda *a, **k: calls.append((a, k)) or True, 'u', capture, smart)
    marker = object()
    context.fence = marker
    assert publish({'id': 'c'}) is True
    args, kwargs = calls[0]
    assert args == ('u', {'id': 'c'})
    assert kwargs['source_fence'] is marker
    if capture:
        assert 'smart_merge_refresh' not in kwargs
        assert kwargs['expected_capture_group'] == ('group', 7)
        assert kwargs['capture_group_notes_refresh'] == ('group', 'reservation')
    elif smart:
        assert kwargs['smart_merge_refresh'] == smart
    else:
        assert set(kwargs) == {'source_fence'}


def test_resolver_operations_are_live_not_import_snapshots(monkeypatch):
    embed = object()
    clock = SimpleNamespace(monotonic=lambda: 7)
    monkeypatch.setattr(stage, 'extract_embedding_from_bytes', embed)
    monkeypatch.setattr(stage, 'time', clock)
    assert stage._audio_ops().extract_embedding_from_bytes is embed
    assert stage._audio_ops().time is clock
    assert lifecycle.LifecycleTransitionError is capture_completion.LifecycleTransitionError


def test_notes_policy_uses_current_writer_bindings(monkeypatch):
    clean = lambda value: dict(value)
    monkeypatch.setattr(conversations, 'clean_structured', clean)
    assert conversations._notes_policy().clean_structured is clean
    data = {'id': 'c', 'structured': {'title': 'Generated', 'overview': 'Generated overview'}}
    conversations._quality_processing_notes(
        'u',
        data,
        {'user_title': 'Manual title', 'user_overview': 'Manual overview'},
        policy=conversations._notes_policy(),
    )
    assert data['structured']['title'] == 'Manual title'
    assert data['structured']['overview'] == 'Manual overview'


def test_storage_download_keeps_live_decoder_binding(monkeypatch):
    seen = []
    monkeypatch.setattr(storage, 'decode_opus_to_pcm', lambda data, **kw: seen.append(data) or b'\0\0' * 8)
    blob = SimpleNamespace(download_as_bytes=lambda **kw: b'encoded')
    bucket = SimpleNamespace(blob=lambda path: blob)
    result = storage.download_and_decode_chunk_blob(bucket, '1.opus', 'u', 16000)
    assert result == b'\0\0' * 8
    assert seen == [b'encoded']


def test_streaming_validation_resolves_rebound_defaults_at_call_time(monkeypatch):
    monkeypatch.setattr(streaming, 'DEFAULT_STT_SERVICE_MODELS', ())
    streaming.validate_streaming_stt_env({'STT_GPU_FLEET_OFF': 'false'})
    monkeypatch.setattr(streaming, 'DEFAULT_STT_SERVICE_MODELS', ('soniox',))
    with pytest.raises(RuntimeError, match='SONIOX_API_KEY is empty'):
        streaming.validate_streaming_stt_env({'STT_GPU_FLEET_OFF': 'false'})


def test_streaming_validation_uses_rebound_logger(monkeypatch):
    calls = []
    monkeypatch.setattr(streaming, 'logger', SimpleNamespace(error=lambda *args: calls.append(args)))
    streaming.validate_streaming_stt_env(
        {'STT_SERVICE_MODELS': 'dg-test', 'STT_GPU_FLEET_OFF': 'false', SELFHOST_DEEPGRAM_ENV: 'false'}
    )
    assert len(calls) == 1
    assert calls[0][1] == ['dg-test']


def test_raw_emulator_imports_completion_owner_only_after_safety_bootstrap():
    script = Path(__file__).parents[1] / 'integration' / 'raw_quiet_recovery_emulator.py'
    tree = ast.parse(script.read_text())
    assert not any(isinstance(node, (ast.Import, ast.ImportFrom)) for node in tree.body)
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'main')
    owner_import = next(
        node
        for node in main.body
        if isinstance(node, ast.ImportFrom)
        and node.module == 'utils.conversations'
        and any(alias.name == 'capture_completion' for alias in node.names)
    )
    asserts = [node for node in main.body if isinstance(node, ast.Assert)]
    assert len(asserts) >= 2
    assert all(node.lineno < owner_import.lineno for node in asserts[:2])
    path_bootstrap = next(
        node for node in main.body if isinstance(node, ast.Expr) and 'sys.path.insert' in ast.unparse(node)
    )
    assert path_bootstrap.lineno < owner_import.lineno
    assert 'patch.object(capture_completion.v3_triggers' in script.read_text()
    assert 'lifecycle.v3_triggers' not in script.read_text()


def test_raw_emulator_rejects_unsafe_environment_before_backend_imports():
    script = Path(__file__).parents[1] / 'integration' / 'raw_quiet_recovery_emulator.py'
    env = {**os.environ, 'FIRESTORE_EMULATOR_HOST': '', 'GOOGLE_CLOUD_PROJECT': 'not-a-demo-project'}
    completed = subprocess.run(
        [sys.executable, str(script)],
        cwd=Path(__file__).parents[3],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert completed.returncode != 0
    assert 'AssertionError' in completed.stderr
    assert 'ModuleNotFoundError' not in completed.stderr
