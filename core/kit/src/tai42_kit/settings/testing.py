"""The settings package's state for the length of a test: its registrations, and the env its settings read."""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from pydantic_settings import BaseSettings

from tai42_kit.settings.cache_registry import reset_all_settings
from tai42_kit.settings.registration import _register
from tai42_kit.settings.registrations import restore_settings_registrations, settings_registrations
from tai42_kit.settings.registry import _REGISTRY, _TAKEN_OUT
from tai42_kit.settings.respawn_class_env import unbind_respawn_class_env

__all__ = ["registered_only", "registrations_kept", "settings_env_cleared"]


@contextmanager
def settings_env_cleared(names: Iterable[str]) -> Iterator[None]:
    """Unset each variable of ``names`` for the block, with every settings cache reset before and after it.

    The variables set on entry are set again on exit.
    """
    kept = {name: os.environ.pop(name) for name in names if name in os.environ}
    reset_all_settings()
    try:
        yield
    finally:
        os.environ.update(kept)
        reset_all_settings()


def _clear_registry() -> None:
    """Drop every registration and the bound respawn-class env."""
    _REGISTRY.clear()
    _TAKEN_OUT.clear()
    unbind_respawn_class_env()


@contextmanager
def registrations_kept() -> Iterator[None]:
    """Run the block; on exit the settings package's registrations are again those of entry.

    The entry registrations come back without a listener being called.
    """
    saved, taken_out = settings_registrations(), dict(_TAKEN_OUT)
    try:
        yield
    finally:
        restore_settings_registrations(saved)
        _TAKEN_OUT.clear()
        _TAKEN_OUT.update(taken_out)


@contextmanager
def registered_only(*settings_classes: type[BaseSettings]) -> Iterator[None]:
    """Hold a registry of ``settings_classes`` alone for the block, then put the earlier one back.

    The bound respawn-class env is dropped before the block and after it; the earlier registrations
    come back without a listener being called.
    """
    try:
        with registrations_kept():
            _clear_registry()
            for cls in settings_classes:
                _register(cls)
            yield
    finally:
        unbind_respawn_class_env()
