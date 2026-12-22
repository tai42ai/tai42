"""The searches of the Redis checkpoint saver, each answered whole or refused.

Redis answers a search it cut short, or did not run at all, like any other: empty over its memory limit, partial
past its time limit. It states the cause in a warning beside the reply, on the RESP3 protocol alone. So every
search goes over a RESP3 client with no time limit, and a warning raises :class:`CheckpointSearchIncompleteError`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from redis.commands.search.result import Result
from redisvl.index import AsyncSearchIndex
from tai42_contract.errors import ErrorKind

if TYPE_CHECKING:
    from redis.asyncio import Redis as AsyncRedis
    from redis.commands.search.query import Query
    from redisvl.schema import IndexSchema


class CheckpointSearchIncompleteError(RuntimeError):
    """The Redis checkpoint store did not answer a search in full."""

    __tai_error_kind__ = ErrorKind.UNAVAILABLE


class WholeAnswerIndex(AsyncSearchIndex):
    """A search index whose every search is read whole, over ``search_client``, a RESP3 client that does not decode."""

    def __init__(self, schema: IndexSchema, *, redis_client: AsyncRedis, search_client: AsyncRedis) -> None:
        """An index over ``redis_client`` that searches through ``search_client``; it owns neither."""
        super().__init__(schema, redis_client=redis_client)
        self._search_client = search_client

    async def search(self, query: Query, query_params: dict[str, Any] | None = None) -> Result:
        """The whole answer to ``query``, which asks for neither scores nor payloads."""
        name = self.schema.index.name
        reply: Any = await self._search_client.ft(name).search(query.timeout(0), query_params=query_params)  # pyright: ignore[reportArgumentType]
        if reply[b"warning"]:
            warnings = "; ".join(warning.decode() for warning in reply[b"warning"])
            raise CheckpointSearchIncompleteError(
                f"the redis checkpoint store did not answer a search of its index {name!r} in full: {warnings}"
            )
        rows: list[Any] = [reply[b"total_results"]]
        for document in reply[b"results"]:
            fields = document.get(b"extra_attributes", {})
            rows += [document[b"id"], [part for field in fields.items() for part in field]]
        return Result(rows, hascontent=True, field_encodings=query._return_fields_decode_as)
