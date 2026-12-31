"""Providers whose settings refuse the value they are given."""

from __future__ import annotations

from pydantic import BaseModel, ValidationError
from tai42_contract.needed_settings import NeedsSettings

from .memory_storage import InMemoryTextStorage


class _Group(BaseModel):
    create_dirs: bool


def refused_value() -> ValidationError:
    """The refusal of a group whose ``create_dirs`` is given ``perhaps``."""
    try:
        _Group.model_validate({"create_dirs": "perhaps"})
    except ValidationError as exc:
        return exc
    raise AssertionError("the group took the value")


class RefusingSandbox(NeedsSettings):
    """Stand-in for a sandbox provider whose settings raise ``refusal`` when read."""

    def __init__(self, refusal: Exception) -> None:
        self._refusal = refusal

    def missing_settings(self) -> tuple[str, ...]:
        raise self._refusal


class RefusingStorage(InMemoryTextStorage):
    """A storage provider whose settings raise ``refusal`` when read."""

    def __init__(self, refusal: Exception) -> None:
        super().__init__()
        self._refusal = refusal

    def missing_settings(self) -> tuple[str, ...]:
        raise self._refusal
