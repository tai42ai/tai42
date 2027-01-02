"""Config managers standing in for the stored env and manifest of a lifecycle under test."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any, NoReturn

from tai42_contract.config.manager import ConfigManager


def _refuse(what: str) -> NoReturn:
    raise AssertionError(f"{what} is not reached")


class UnreadConfig(ConfigManager):
    """A config manager nothing may read or write; a stand-in overrides what its test stores."""

    def exclusive_write(self) -> AbstractContextManager[None]:
        _refuse("the stored config's write lock")

    def read_env(self) -> dict[str, str]:
        _refuse("the stored env")

    def write_env(self, config: dict[str, str]) -> None:
        _refuse("a write of the stored env")

    def replace_env(self, config: dict[str, str]) -> None:
        _refuse("a replace of the stored env")

    def read_manifest(self) -> dict[str, Any]:
        _refuse("the stored manifest")

    def read_manifest_preserved(self) -> dict[str, Any]:
        _refuse("the stored manifest")

    def read_defaults_manifest_preserved(self) -> dict[str, Any]:
        _refuse("the defaults manifest")

    def mutate_manifest(self, mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        _refuse("a change of the stored manifest")

    def replace_manifest(self, document: dict[str, Any]) -> dict[str, Any]:
        _refuse("a replace of the stored manifest")


class EmptyStoreConfig(UnreadConfig):
    """Embedded/test runtime with no external manifest file or env store: ``read_manifest``
    raises ``FileNotFoundError`` so ``_refresh_manifest_mcp`` keeps its in-memory
    rows, and ``read_env`` raises it so the boot audit sees an empty store."""

    def read_manifest(self) -> dict[str, Any]:
        raise FileNotFoundError("no external manifest")

    def read_env(self) -> dict[str, str]:
        raise FileNotFoundError("no stored env")


class EnvConfig(UnreadConfig):
    """A config manager whose stored env is ``env``."""

    def __init__(self, env: dict[str, str]) -> None:
        self._env = env

    def read_env(self) -> dict[str, str]:
        return dict(self._env)
