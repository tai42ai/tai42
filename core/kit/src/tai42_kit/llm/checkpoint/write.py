"""What a store's write preparation works with: the thread's value store and the kit's tools for one write."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from langgraph.checkpoint.serde.types import _DeltaSnapshot

from tai42_kit.llm.checkpoint.chunking import CheckpointReferenceError, ValueChunker
from tai42_kit.llm.checkpoint.pre_encoded import PreEncodedValue

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import BaseCheckpointSaver

    from tai42_kit.llm.checkpoint.checkpoint import _GuardedSerializer
    from tai42_kit.llm.checkpoint.chunking import ValueEncoding
    from tai42_kit.llm.checkpoint.value_store import CheckpointValueStore


@dataclass(frozen=True)
class CheckpointWrite:
    """What the kit hands a store's write preparation: the thread's value store and the kit's tools.

    ``saver`` is the store's own saver, ``values`` the value store the write's large values go to,
    ``encoding`` the store's value encoding and ``threshold`` the encoded size above which a value is
    stored once; ``None`` stores every value inline, and no preparation runs. ``shared`` holds the digest
    of every value the write references, with its encoding where the write has it.
    """

    saver: BaseCheckpointSaver
    config: RunnableConfig
    thread_id: str
    values: CheckpointValueStore
    encoding: ValueEncoding
    threshold: int | None
    shared: dict[str, tuple[str, bytes] | None] = field(default_factory=dict)

    def chunker(self) -> ValueChunker:
        """A chunker over the store's encoding and the threshold."""
        return ValueChunker(self.encoding, self.threshold)

    def inline_form(self, encoded: tuple[str, bytes]) -> tuple[str, bytes]:
        """The ``(type, bytes)`` to hand the saver for a value the store's encoding encoded as ``encoded``.

        It is the form the saver's guarded serializer stores, so the saver reads it back.
        """
        return cast("_GuardedSerializer", self.saver.serde).inline_form(encoded)

    def encoded_form(self, value: Any, chunker: ValueChunker) -> PreEncodedValue:
        """``value`` chunked by ``chunker``, as the saver is handed it: encoded once, its large values referenced."""
        rewritten, encoded = chunker.chunk(value)
        return PreEncodedValue(self.inline_form(encoded), references=rewritten is not value)

    def channel_form(self, value: Any, chunker: ValueChunker) -> Any:
        """The :meth:`encoded_form` of a channel's ``value``; a delta snapshot is handed back rebuilt."""
        if isinstance(value, _DeltaSnapshot):
            # The saver marks a snapshot by its type: it stays one, its payload chunked in place.
            snapshot, _encoded = chunker.chunk(value)
            return snapshot
        return self.encoded_form(value, chunker)

    async def store(self, digests: Collection[str], blobs: Mapping[str, tuple[str, bytes]]) -> None:
        """Have every digest of ``digests`` held when the write lands, a missing one stored from ``blobs``."""
        self.shared.update({digest: blobs.get(digest) for digest in digests})

    async def put_missing(self, values: CheckpointValueStore | None = None) -> bool:
        """Re-arm every value the write references and store those its thread lacks; whether it lacked any.

        ``values`` is the value store to use in place of the write's own. A value the thread lacks and this write
        does not encode raises :class:`~tai42_kit.llm.checkpoint.chunking.CheckpointReferenceError` naming the
        thread and the digest.
        """
        missing, unknown = await self.put_lacking(self.shared, self.values if values is None else values)
        if unknown:
            raise CheckpointReferenceError(
                f"checkpoint thread {self.thread_id!r} references a value {min(unknown)} it does not hold and this "
                "write does not encode"
            )
        return bool(missing)

    async def put_lacking(
        self, referenced: Mapping[str, tuple[str, bytes] | None], values: CheckpointValueStore
    ) -> tuple[set[str], set[str]]:
        """Re-arm every digest of ``referenced`` in ``values`` and store those the thread lacks from their encodings.

        Returns the digests the thread lacked, and those of them ``referenced`` holds no encoding of; where there is
        one, nothing is stored.
        """
        if not referenced:
            return set(), set()
        import asyncio

        missing = await values.touch(self.thread_id, referenced)
        encoded = {digest: blob for digest in missing if (blob := referenced[digest]) is not None}
        unknown = missing - encoded.keys()
        if encoded and not unknown:
            encoding = self.encoding
            stored = await asyncio.to_thread(lambda: {d: encoding.store_form(blob) for d, blob in encoded.items()})
            await values.put(self.thread_id, stored)
        return missing, unknown
