"""Every close of a client runs to its end through a cancellation of its caller, then the cancellation is raised."""

import asyncio
from collections.abc import Callable, Coroutine
from contextlib import AbstractAsyncContextManager
from typing import ClassVar

from tai42_kit.client_epoch import advance_client_epoch, current_client_epoch
from tai42_kit.clients import PooledClient, client_ctx, drain_epoch
from tai42_kit.clients.base import _shutdown_all_clients
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until

from ._counting_pooled_client import FakeConnection


class _SlowClosingClient(PooledClient[FakeConnection]):
    """A client whose close takes several wake-ups, as a driver's disconnect does; each close begun is noted."""

    closes_begun: ClassVar[list[FakeConnection]]
    created: ClassVar[list[FakeConnection]]
    create_held: ClassVar[asyncio.Event | None] = None

    async def _create(self, **kwargs):
        connection = FakeConnection(**kwargs)
        type(self).created.append(connection)
        if self.create_held is not None:
            await park_until(self.create_held)
        return connection

    async def _close(self, client: FakeConnection) -> None:
        type(self).closes_begun.append(client)
        for _ in range(3):
            await asyncio.sleep(0)
        client.closed = True


def _slow_closing_class() -> type[_SlowClosingClient]:
    """A fresh :class:`_SlowClosingClient` subclass, so its pool and its notes start empty."""

    class _Client(_SlowClosingClient):
        closes_begun: ClassVar[list[FakeConnection]] = []
        created: ClassVar[list[FakeConnection]] = []

    return _Client


async def _until_a_close_begins(cls: type[_SlowClosingClient]) -> None:
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while not cls.closes_begun:
            await asyncio.sleep(0)


async def _cancelled_while_it_closes(
    cls: type[_SlowClosingClient], closing: Callable[[], Coroutine[object, object, object]]
) -> bool:
    """Run ``closing``; cancel it once a close of ``cls`` has begun. Whether the cancel was raised."""
    task = asyncio.create_task(closing())
    await _until_a_close_begins(cls)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return task.cancelled()


async def _pooled(*classes: type[_SlowClosingClient]) -> list[FakeConnection]:
    """One pooled client of each of ``classes``, its lease released."""
    pooled = []
    for cls in classes:
        async with client_ctx(cls, url="a") as conn:
            pooled.append(conn)
    return pooled


async def _cancelled_again_while_it_closes(
    lease: Callable[[], AbstractAsyncContextManager[FakeConnection]], *, retire_the_epoch: bool = False
) -> tuple[asyncio.Task[None], FakeConnection]:
    """Lease a client and hold it; cancel the holder, then cancel it again while its client closes.

    With ``retire_the_epoch`` the client's epoch retires while it is leased, so its release closes it.
    """
    entered: asyncio.Future[FakeConnection] = asyncio.get_running_loop().create_future()

    async def hold() -> None:
        async with lease() as conn:
            if retire_the_epoch:
                advance_client_epoch()
            entered.set_result(conn)
            await asyncio.Event().wait()

    task = asyncio.create_task(hold())
    conn = await entered
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return task, conn


async def test_a_fresh_client_whose_user_is_cancelled_again_while_it_closes_is_closed_then_the_cancel_raised():
    cls = _slow_closing_class()
    task, conn = await _cancelled_again_while_it_closes(lambda: client_ctx(cls, fresh=True, url="a"))
    assert task.cancelled()
    assert conn.closed is True


async def test_a_retired_client_whose_last_holder_is_cancelled_again_while_it_closes_is_closed_then_the_cancel_raised():
    cls = _slow_closing_class()
    task, conn = await _cancelled_again_while_it_closes(lambda: client_ctx(cls, url="a"), retire_the_epoch=True)
    assert task.cancelled()
    assert conn.closed is True


async def test_a_client_created_under_an_epoch_retired_meanwhile_is_closed_through_a_cancel_then_it_is_raised():
    cls = _slow_closing_class()
    cls.create_held = asyncio.Event()

    async def lease() -> None:
        async with client_ctx(cls, url="a"):
            pass

    task = asyncio.create_task(lease())
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while not cls.created:
            await asyncio.sleep(0)
    advance_client_epoch()
    cls.create_held.set()
    await _until_a_close_begins(cls)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    assert cls.closes_begun == cls.created[:1]
    assert cls.created[0].closed is True


async def test_a_disconnected_client_is_closed_through_a_cancel_then_it_is_raised():
    cls = _slow_closing_class()

    async def disconnected() -> None:
        async with client_ctx(cls, url="a"):
            raise ConnectionError("the server went away")

    assert await _cancelled_while_it_closes(cls, disconnected)
    assert cls.created[0].closed is True


async def test_a_close_of_one_pooled_client_runs_through_a_cancel_then_it_is_raised():
    cls = _slow_closing_class()
    (conn,) = await _pooled(cls)
    assert await _cancelled_while_it_closes(cls, lambda: cls().close(url="a"))
    assert conn.closed is True


async def test_a_close_of_every_match_closes_each_through_a_cancel_then_it_is_raised():
    cls = _slow_closing_class()
    (first,) = await _pooled(cls)
    async with client_ctx(cls, url="b") as second:
        pass
    assert await _cancelled_while_it_closes(cls, lambda: cls().close_where(lambda identity: True))
    assert [first.closed, second.closed] == [True, True]


async def test_a_shutdown_cancelled_closes_every_class_s_clients_then_the_cancel_is_raised():
    first, second = _slow_closing_class(), _slow_closing_class()
    pooled = await _pooled(first, second)
    assert await _cancelled_while_it_closes(first, _shutdown_all_clients)
    assert [conn.closed for conn in pooled] == [True, True]


async def test_a_drain_cancelled_closes_every_class_s_clients_of_its_epoch_then_the_cancel_is_raised():
    first, second = _slow_closing_class(), _slow_closing_class()
    pooled = await _pooled(first, second)
    retired = current_client_epoch()
    advance_client_epoch()
    assert await _cancelled_while_it_closes(first, lambda: drain_epoch(retired, 1.0))
    assert [conn.closed for conn in pooled] == [True, True]
