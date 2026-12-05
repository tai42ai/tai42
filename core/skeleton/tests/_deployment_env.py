"""The deployment env a test runs under: names cleared from it, and the current env captured as it."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from tai42_skeleton.config.deployment_env import capture_deployment_env, reset_deployment_env


@contextmanager
def env_cleared_of(monkeypatch: pytest.MonkeyPatch, prefixes: tuple[str, ...]) -> Iterator[None]:
    """Run with no env var starting with one of ``prefixes`` and no applied-env key recorded. A stored-env
    apply writes ``os.environ`` directly; what it wrote under ``prefixes`` is dropped on exit, before the
    monkeypatch restores the values the test started with."""
    from tai42_skeleton.app import applied_env

    for key in list(os.environ):
        if key.upper().startswith(prefixes):
            monkeypatch.delenv(key)
    monkeypatch.setattr(applied_env, "_loaded_env_keys", set())
    yield
    for key in list(os.environ):
        if key.upper().startswith(prefixes):
            del os.environ[key]


def recapture_deployment_env() -> None:
    """Capture the current ``os.environ`` as the deployment env, replacing the test's own first capture.

    A test that models a name the deployment sets sets it, then calls this.
    """
    reset_deployment_env()
    capture_deployment_env()
