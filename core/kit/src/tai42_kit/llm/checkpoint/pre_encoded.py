"""The values the kit encodes ahead of a saver, which the saver's serializer stores as they are."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


class PreEncodedValue:
    """A checkpoint value the kit already encoded: the saver's serializer returns ``encoded`` as it is.

    ``references``: the value holds a reference to a shared value, so its type tag carries
    :data:`~tai42_kit.llm.checkpoint.checkpoint.REFERENCING_TYPE_SUFFIX`.
    """

    __slots__ = ("encoded", "references")

    def __init__(self, encoded: tuple[str, bytes], *, references: bool = False) -> None:
        """``encoded``: the ``(type, bytes)`` pair the serializer returns for this value."""
        self.encoded = encoded
        self.references = references


class PreEncodedCheckpoint(dict[str, Any]):
    """A checkpoint the kit already encoded whole, carrying the checkpoint's keys for the library saver.

    The library saver reads the checkpoint's id and copies it before handing it to its serializer;
    the copy keeps the encoding, and the serializer returns ``encoded`` as it is. ``references``: as
    :class:`PreEncodedValue`.
    """

    def __init__(self, checkpoint: Mapping[str, Any], encoded: tuple[str, bytes], *, references: bool = False) -> None:
        """``encoded``: the ``(type, bytes)`` pair the serializer returns for this checkpoint."""
        super().__init__(checkpoint)
        self.encoded = encoded
        self.references = references

    def copy(self) -> PreEncodedCheckpoint:  # pyright: ignore[reportIncompatibleMethodOverride]
        """A shallow copy that keeps the encoding."""
        return PreEncodedCheckpoint(self, self.encoded, references=self.references)
