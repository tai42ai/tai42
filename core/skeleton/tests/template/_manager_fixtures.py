"""A ResourceManager over an in-memory ``Storage`` double that records every load, delete and set delete, and
the count of its compiled-template cache.

A load of a held path waits until the test releases it, so a test can see which loads are in flight
together; a path given a failure raises it when loaded.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence

from tai42_contract.template import TemplateEviction
from tai42_contract.tools import ReferenceHolder
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until

from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.template import ResourceManager
from tai42_skeleton.template.store_writes import WriteJudgment

from .._fakes.memory_storage import InMemoryTextStorage
from .._fakes.stored_use import EveryStoredIdUsable


class _InMemoryStorage(InMemoryTextStorage):
    def __init__(self, items: dict[str, str] | None = None) -> None:
        super().__init__(items)
        self.deleted: list[str] = []
        self.set_deletes: list[list[str]] = []
        self.loads: list[str] = []
        self.cancelled_loads: list[str] = []
        self.failures: dict[str, Exception] = {}
        self.in_flight = 0
        self.max_in_flight = 0
        self._held: dict[str, asyncio.Event] = {}

    def hold(self, *paths: str) -> asyncio.Event:
        """Hold every load of ``paths`` until the returned event is set."""
        release = asyncio.Event()
        for path in paths:
            self._held[path] = release
        return release

    async def until_in_flight(self, count: int) -> None:
        """Return once ``count`` loads are in flight together; a second's wait means they are not."""
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while self.in_flight < count:
                await asyncio.sleep(0)

    async def load(self, path: str) -> str:
        self.loads.append(path)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        # A load answers the text stored when it began, as a read that a write lands behind does.
        stored = self.items.get(path)
        try:
            held = self._held.get(path)
            if held is not None:
                await park_until(held)
            if path in self.failures:
                raise self.failures[path]
            if stored is None:
                raise FileNotFoundError(path)
            return stored
        except asyncio.CancelledError:
            self.cancelled_loads.append(path)
            raise
        finally:
            self.in_flight -= 1

    async def delete(self, path: str) -> None:
        self.deleted.append(path)
        await super().delete(path)

    async def delete_objects(self, paths: Sequence[str]) -> None:
        self.set_deletes.append(list(paths))
        await super().delete_objects(paths)


async def _no_holders() -> dict[str, list[ReferenceHolder]]:
    return {}


async def _held_through_no_store(ids: frozenset[str]) -> list[ReferenceHolder]:
    return []


async def _no_write_refusals(template_id: str, content: str | bytes) -> list[ReferenceHolder]:
    return []


def write_referee_judging(
    judge: Callable[[str, str | bytes], Awaitable[list[ReferenceHolder]]],
) -> Callable[[str, str | bytes], Awaitable[WriteJudgment]]:
    """A write referee that reads no record and whose judgment is ``judge`` of the written id and content."""

    async def referee(template_id: str, content: str | bytes) -> WriteJudgment:
        async def judgment() -> list[ReferenceHolder]:
            return await judge(template_id, content)

        return judgment

    return referee


_no_write_referee = write_referee_judging(_no_write_refusals)


def _manager(
    items: dict[str, str] | None = None,
    held_templates: Callable[[], Awaitable[dict[str, list[ReferenceHolder]]]] = _no_holders,
    write_referee: Callable[[str, str | bytes], Awaitable[WriteJudgment]] = _no_write_referee,
    *,
    held_through_store: Callable[[frozenset[str]], Awaitable[list[ReferenceHolder]]] = _held_through_no_store,
    on_evicted: Callable[[TemplateEviction], None] = lambda _eviction: None,
) -> tuple[ResourceManager, _InMemoryStorage]:
    registry = StorageRegistry()
    store = _InMemoryStorage(items)
    registry.register_storage(lambda: store)  # type: ignore[arg-type]
    manager = ResourceManager(
        registry.provider,
        on_evicted=on_evicted,
        held_templates=held_templates,
        held_through_store=held_through_store,
        write_referee=write_referee,
        stored_uses=EveryStoredIdUsable,
    )
    return manager, store


def compiled_cache_size(manager: ResourceManager) -> int:
    """The count of compiled templates ``manager`` holds; its compiled cache is on."""
    info = manager.get_cache_info()
    assert info is not None
    return info.currsize
