"""The Redis saver serializer's write side for a value the kit saver did not encode first."""

from __future__ import annotations

from typing import Any, override

from tai42_kit.llm.checkpoint.chunking import ValueChunker
from tai42_kit.llm.checkpoint.codec import FaithfulRedisSerializer
from tai42_kit.llm.checkpoint.envelope import CheckpointCodec
from tai42_kit.llm.checkpoint.redis_values import RedisCheckpointEncoder, RedisJsonValueEncoding


def _is_checkpoint(obj: Any) -> bool:
    return isinstance(obj, dict) and "channel_values" in obj and "channel_versions" in obj


class RedisFaithfulCodec(CheckpointCodec):
    """The Redis saver serializer's write side for a value the kit saver did not encode first.

    ``dumps_typed`` receives a whole checkpoint or one pending-write value, never checkpoint metadata. It
    shares no value (it has no thread and no store): a value above the threshold is compressed inline.
    """

    def __init__(self, threshold: int | None) -> None:
        """``threshold``: the encoded size in bytes above which a value is compressed; ``None`` never compresses."""
        self._encoder = RedisCheckpointEncoder(RedisJsonValueEncoding(FaithfulRedisSerializer(), threshold))

    @override
    def dumps_typed(self, inner: FaithfulRedisSerializer, obj: Any) -> tuple[str, bytes]:
        """Rewrite ``obj`` into JSON-faithful form and encode it once."""
        chunker = ValueChunker(self._encoder.encoding, None)
        if _is_checkpoint(obj):
            return "json", self._encoder.encode_checkpoint(obj, {}, chunker)
        return self._encoder.encode_write(obj, chunker)

    @override
    def inline_form(self, inner: FaithfulRedisSerializer, encoded: tuple[str, bytes]) -> tuple[str, bytes]:
        """The JSON text as it is: the Redis document holds it inline."""
        return encoded

    def loads_typed(self, inner: FaithfulRedisSerializer, data: tuple[str, bytes]) -> Any:
        """Decode through the Redis serializer, whose reviver decodes every kit envelope."""
        return inner.loads_typed(data)
