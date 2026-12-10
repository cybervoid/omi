"""Startup-only streaming credential validation; no import-time environment reads."""

import os
from typing import Any
from config.live_stt_gpu_fleet import gpu_fleet_off
from config.stt_provider_policy import (
    selfhost_deepgram_enabled,
    SELFHOST_DEEPGRAM_ENV,
)


def validate_streaming_stt_env(env: Any = None, *, defaults, logger) -> None:
    """Fail listen/pusher startup when soniox is listed without a key.

    Selection already skips an empty key, but the listed slot still looks like
    a next hop in the documented chain. Do not print secret values.
    """
    source = os.environ if env is None else env

    models = source.get('STT_SERVICE_MODELS', ','.join(defaults))
    listed = [model.strip() for model in models.split(',') if model.strip()]
    if ('soniox' in listed or gpu_fleet_off(source)) and not (source.get('SONIOX_API_KEY') or '').strip():
        raise RuntimeError(
            'STT_SERVICE_MODELS lists soniox but SONIOX_API_KEY is empty; '
            'remove soniox from the serving chain or set the key'
        )
    # Deepgram retired 2026-08-27 (no contract); do not route or add keys. A
    # legacy dg-* slot is inert (policy refuses to admit it), so this is a loud
    # startup error rather than a crash: remove the slot.
    retired = [model for model in listed if model.startswith('dg-')]
    if retired and selfhost_deepgram_enabled(source):
        # Self-host opt-in: Deepgram is this deployment's serving provider, so the
        # missing key is the startup failure rather than the listed slot.
        if not (source.get('DEEPGRAM_API_KEY') or '').strip():
            raise RuntimeError(
                f'{SELFHOST_DEEPGRAM_ENV} is on and STT_SERVICE_MODELS lists Deepgram, but DEEPGRAM_API_KEY is empty'
            )
    elif retired:
        logger.error('STT_SERVICE_MODELS lists retired Deepgram models %s; remove the slot', retired)
