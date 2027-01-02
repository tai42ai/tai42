"""The msgpack value encoding: a store whose saver writes values through its serializer's msgpack form.

A value is encoded by the saver's own serializer (no codec), exactly as the library stores it, and a
reference is a :class:`~tai42_kit.llm.checkpoint.chunking.CheckpointValueRef` inside the msgpack blob, a type
of its own that no data can be taken for. Any store whose saver encodes values with ``serde.dumps_typed`` may
use it.
"""

from __future__ import annotations

import dataclasses
import zlib
from typing import Any, Final

from tai42_contract.byte_text import byte_count_text

from tai42_kit.llm.checkpoint.chunking import CheckpointReferenceError, CheckpointValueRef, ValueEncoding
from tai42_kit.llm.checkpoint.envelope import COMPRESSED_BLOB_TYPE, ZLIB_LEVEL
from tai42_kit.llm.checkpoint.value_store import StoredBlob

_MSGPACK: Final = "msgpack"


class MsgpackValueEncoding(ValueEncoding):
    """A store's msgpack encoding, for the chunker, its value store and the resolver."""

    def __init__(self, serde: Any, compress_threshold: int | None) -> None:
        """Encode through ``serde``'s inner serializer; a value-store blob above ``compress_threshold`` is compressed.

        ``serde`` is the guarded serializer the kit installs on the saver.
        """
        self._serde = serde
        self._compress_threshold = compress_threshold

    def encode(self, value: Any) -> tuple[str, bytes]:
        """The ``(type, bytes)`` the library serializer writes for ``value``."""
        return self._serde.dumps_plain_typed(value)

    def with_serializer(self, serde: Any) -> MsgpackValueEncoding:
        """This encoding, with its compress threshold, through ``serde``."""
        return MsgpackValueEncoding(serde, self._compress_threshold)

    def reference(self, ref: CheckpointValueRef) -> Any:
        """The reference itself, which the serializer writes under its own type."""
        return ref

    def as_reference(self, value: Any) -> CheckpointValueRef | None:
        """A reference as msgpack reads it back, its closure, a list there, a tuple again."""
        if not isinstance(value, CheckpointValueRef):
            return None
        return dataclasses.replace(value, closure=tuple(value.closure))

    def store_form(self, encoded: tuple[str, bytes]) -> StoredBlob:
        """The blob, zlib compressed under its own type tag when it is msgpack above the compress threshold."""
        type_, data = encoded
        if type_ == _MSGPACK and self._compress_threshold is not None and len(data) > self._compress_threshold:
            return StoredBlob(COMPRESSED_BLOB_TYPE, zlib.compress(data, ZLIB_LEVEL))
        return StoredBlob(type_, data)

    def decode(self, blob: StoredBlob, ref: CheckpointValueRef, thread_id: Any) -> Any:
        """Decompress and decode ``blob``."""
        type_, data = blob.type, blob.data
        if type_ == COMPRESSED_BLOB_TYPE:
            try:
                data = zlib.decompress(data)
            except zlib.error as exc:
                raise CheckpointReferenceError(
                    f"checkpoint thread {thread_id!r} value {ref.digest} cannot be decompressed: {exc}"
                ) from exc
            type_ = _MSGPACK
        if len(data) != ref.size:
            raise CheckpointReferenceError(
                f"checkpoint thread {thread_id!r} value {ref.digest} is {byte_count_text(len(data))}, its reference"
                f" records {ref.size}; the thread cannot be read — delete it"
            )
        return self._serde.loads_typed((type_, data))
