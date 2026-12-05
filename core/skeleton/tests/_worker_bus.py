"""The worker bus a deployment runs with, and the skeleton major its settings are built for."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import bus_settings as bus_settings_module


def enable_bus(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the worker bus at a Redis URL, so the deployment runs with a bus; a fake connection stands in."""
    monkeypatch.setenv("TAI_BUS_REDIS_URL", "redis://localhost:6379/0")
    reset_all_settings()


def disable_bus(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave the worker bus unset, so the deployment runs with no bus."""
    monkeypatch.delenv("TAI_BUS_REDIS_URL", raising=False)
    reset_all_settings()


@contextmanager
def another_skeleton_major(monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    """Run the block as a skeleton of a major other than the running one, and yield that major.

    Bus settings built inside the block are the settings of a worker of that major, so one
    process can hold workers of two majors on one Redis.
    """
    other = bus_settings_module.skeleton_major() + 1
    with monkeypatch.context() as patch:
        patch.setattr(bus_settings_module, "skeleton_major", lambda: other)
        yield other
