"""A search the Redis checkpoint store does not answer in full raises, whatever the store was doing with the answer.

The server is a search client giving the replies a Redis 8 gave. The saver's other client has no server behind it, so
a command sent before the search was judged would fail with a connection error in place of the search's own."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from redis.asyncio import Redis as AsyncRedis
from redisvl.query import CountQuery, FilterQuery
from redisvl.query.filter import Tag
from tai42_contract.errors import ErrorKind, error_kind

from tai42_kit.llm.checkpoint import CheckpointResource, checkpoint_provider, delete_checkpoint_thread
from tai42_kit.llm.checkpoint.checkpoint import get_saver_from_resource
from tai42_kit.llm.checkpoint.redis_saver import GuardedAsyncRedisSaver
from tai42_kit.llm.checkpoint.redis_search import CheckpointSearchIncompleteError
from tai42_kit.llm.checkpoint.stores.redis import RedisCheckpointValueStore, RedisFinishedThreadLedger, RedisHandle

_OUT_OF_MEMORY = b"Coordinator failed to execute the query due to insufficient memory"
_OUT_OF_TIME = b"Timeout limit was reached"
_CONFIG: Any = {"configurable": {"thread_id": "t", "checkpoint_ns": ""}}


def _reply(*results: dict[bytes, Any], warning: bytes | None = None) -> dict[bytes, Any]:
    warnings = [] if warning is None else [warning]
    return {
        b"attributes": [],
        b"format": b"STRING",
        b"results": list(results),
        b"total_results": len(results),
        b"warning": warnings,
    }


class _SearchClient(AsyncRedis):
    """A RESP3 client whose every command is answered with ``reply``."""

    def __init__(self, reply: Any) -> None:
        super().__init__(host="127.0.0.1", port=1, protocol=3)
        self.reply = reply
        self.sent: list[tuple[Any, ...]] = []

    async def execute_command(self, *args: Any, **options: Any) -> Any:
        self.sent.append(args)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _store(reply: Any) -> tuple[CheckpointResource, _SearchClient]:
    client, search_client = AsyncRedis(host="127.0.0.1", port=1), _SearchClient(reply)
    saver = GuardedAsyncRedisSaver(redis_client=client, search_client=search_client)
    handle = RedisHandle(saver, client, search_client)
    values = RedisCheckpointValueStore(client, 60)
    return CheckpointResource("redis", handle, RedisFinishedThreadLedger(client), values), search_client


async def _listing(resource: CheckpointResource) -> None:
    async for _ in get_saver_from_resource("redis", resource).alist(_CONFIG):
        pass


async def _delete(resource: CheckpointResource) -> None:
    await delete_checkpoint_thread(get_saver_from_resource("redis", resource), "t", provider="redis")


async def _keep(resource: CheckpointResource) -> None:
    await checkpoint_provider("redis").keep_thread(resource, "t", datetime(2031, 1, 2, tzinfo=UTC))


async def _prune(resource: CheckpointResource) -> None:
    await resource.handle.saver.aprune(["t"])


pytestmark = pytest.mark.usefixtures("noop_monitoring")

_USES = [_listing, _delete, _keep, _prune]


@pytest.mark.parametrize("warning", [_OUT_OF_MEMORY, _OUT_OF_TIME], ids=["memory", "time"])
@pytest.mark.parametrize("use", _USES)
async def test_an_answer_that_is_not_whole_raises_before_any_key_is_touched(use: Any, warning: bytes) -> None:
    resource, search_client = _store(_reply(warning=warning))
    with pytest.raises(CheckpointSearchIncompleteError) as raised:
        await use(resource)
    assert str(raised.value) == (
        f"the redis checkpoint store did not answer a search of its index 'checkpoint' in full: {warning.decode()}"
    )
    assert error_kind(raised.value) is ErrorKind.UNAVAILABLE
    assert len(search_client.sent) == 1


@pytest.mark.parametrize("use", _USES)
async def test_no_search_has_a_time_limit(use: Any) -> None:
    resource, search_client = _store(_reply(warning=_OUT_OF_TIME))
    with pytest.raises(CheckpointSearchIncompleteError):
        await use(resource)
    [(command, _index, _query, *options)] = search_client.sent
    assert command == "FT.SEARCH"
    assert options[options.index("TIMEOUT") + 1] == 0


async def test_a_server_error_is_raised_as_it_is() -> None:
    refused = ConnectionError("the server is down")
    resource, _search_client = _store(refused)
    with pytest.raises(ConnectionError) as raised:
        await _keep(resource)
    assert raised.value is refused


async def test_a_whole_answer_is_read_document_by_document() -> None:
    fields = {b"checkpoint_ns": b"a", b"blob": b"\xff"}
    held = {b"id": b"checkpoint:t:a", b"extra_attributes": fields, b"values": []}
    named_alone = {b"id": b"checkpoint:t:b", b"values": []}
    resource, _search_client = _store(_reply(held, named_alone))
    index = resource.handle.saver.checkpoints_index
    query = FilterQuery(filter_expression=Tag("thread_id") == "t")
    found = await index.search(query.return_fields("checkpoint_ns", "blob", skip_decode="blob"))
    assert found.total == 2
    assert [vars(document) for document in found.docs] == [
        {"id": "checkpoint:t:a", "payload": None, "checkpoint_ns": "a", "blob": b"\xff"},
        {"id": "checkpoint:t:b", "payload": None},
    ]
    assert await index.query(CountQuery(filter_expression=Tag("thread_id") == "t")) == 2


@pytest.mark.parametrize(
    ("option", "query"),
    [
        ("protocol", "protocol=2"),
        ("decode_responses", "decode_responses=True"),
        ("decode_responses", "socket_timeout=5&decode_responses=0"),
    ],
)
async def test_an_address_option_that_contradicts_the_store_is_refused_at_open(option: str, query: str) -> None:
    with pytest.raises(ValueError, match=f"the option '{option}'") as raised:
        await checkpoint_provider("redis").open(f"redis://:secret@127.0.0.1:1/0?{query}")
    assert str(raised.value) == (
        f"the redis checkpoint store's address (LLM_PROVIDER_CHECKPOINT_CONN_STRING) carries the option {option!r}, "
        "which contradicts what the store needs of its connection; remove the option from the address"
    )
