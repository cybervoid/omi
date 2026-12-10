"""Shared lifecycle refusal identity without importing mutation owners."""


class LifecycleTransitionError(ValueError):
    """Raised when an intent would reopen or otherwise violate a terminal lifecycle."""
