"""The turns of one open form: its acts run one at a time, in the order they arrived, on whatever worker.

Each act takes a ticket at its arrival, before its request is acknowledged, and waits until every ticket before
it is done. A ticket is leased: its worker renews it while the act waits and runs, and the ticket of a worker
that died lapses, so the acts behind it go on.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Final, cast

from tai42_channel_slack.correlation import open_redis, view_key

logger = logging.getLogger(__name__)

_TURNS_KEY = "channel:slack:view-turns:{view_id}"
_LEASES_KEY = "channel:slack:view-leases:{view_id}"

LEASE_SECONDS: Final = 30
_RENEW_SECONDS: Final = 10
_POLL_SECONDS: Final = 0.1

# Every script: KEYS = the view's tickets in order, their leases' ends; ARGV = this ticket, the lease in
# milliseconds. ``head`` becomes the first ticket whose lease stands, the lapsed ones before it dropped.
_HEAD_LUA = (
    "local clock = redis.call('TIME') "
    "local now = clock[1] * 1000 + math.floor(clock[2] / 1000) "
    "local head = redis.call('LINDEX', KEYS[1], 0) "
    "while head and head ~= ARGV[1] and tonumber(redis.call('HGET', KEYS[2], head) or 0) <= now do "
    "  redis.call('LPOP', KEYS[1]) "
    "  redis.call('HDEL', KEYS[2], head) "
    "  head = redis.call('LINDEX', KEYS[1], 0) "
    "end "
)
_LEASE_LUA = (
    "redis.call('HSET', KEYS[2], ARGV[1], now + ARGV[2]) "
    "redis.call('PEXPIRE', KEYS[1], ARGV[2] * 2) "
    "redis.call('PEXPIRE', KEYS[2], ARGV[2] * 2) "
)

# KEYS[3] = the view's record. Answers whether no ticket stood before this one, and the paints so far.
_ARRIVE_LUA = (
    f"{_HEAD_LUA}"
    "redis.call('RPUSH', KEYS[1], ARGV[1]) "
    f"{_LEASE_LUA}"
    "return {head and 0 or 1, tonumber(redis.call('HGET', KEYS[3], 'paints') or 0)}"
)

# Renews the ticket. 1 = its turn, 0 = another's, -1 = the ticket lapsed and was dropped.
_RENEW_LUA = (
    "if redis.call('HEXISTS', KEYS[2], ARGV[1]) == 0 then return -1 end "
    f"{_HEAD_LUA}{_LEASE_LUA}"
    "return head == ARGV[1] and 1 or 0"
)

# 1 = the ticket was still held, 0 = it had lapsed and was dropped.
_LEAVE_LUA = "redis.call('LREM', KEYS[1], 1, ARGV[1]) return redis.call('HDEL', KEYS[2], ARGV[1])"


class ViewTurnLostError(Exception):
    """The act's ticket lapsed: another act of the view may have run beside it."""


@dataclass(frozen=True)
class ViewTurn:
    """An act's place among the acts of its view.

    ``free`` is whether no act stood before it at its arrival, ``paints`` the view's paints at that moment.
    """

    view_id: str
    ticket: str
    free: bool
    paints: int


async def arrive(view_id: str) -> ViewTurn:
    """Take the next turn of ``view_id``; an act that never runs loses it when its lease lapses."""
    ticket = secrets.token_hex(16)
    free, paints = await _run(_ARRIVE_LUA, view_id, ticket, view_key(view_id))
    return ViewTurn(view_id=view_id, ticket=ticket, free=free == 1, paints=paints)


@asynccontextmanager
async def held(turn: ViewTurn) -> AsyncIterator[None]:
    """Wait for ``turn``, hold it while the block runs, and leave it on any exit.

    Raises :class:`ViewTurnLostError` when the ticket lapsed before its turn, or while the block ran.
    """
    try:
        while not await _renew(turn):
            await asyncio.sleep(_POLL_SECONDS)
        renewal = asyncio.create_task(_keep_renewed(turn))
        try:
            yield
        finally:
            renewal.cancel()
            await asyncio.wait((renewal,))
    except BaseException:
        await _leave(turn)
        raise
    if not await _leave(turn):
        raise ViewTurnLostError(turn.view_id)


async def _renew(turn: ViewTurn) -> bool:
    """Renew the ticket's lease; whether its turn has come."""
    place = await _run(_RENEW_LUA, turn.view_id, turn.ticket)
    if place == -1:
        raise ViewTurnLostError(turn.view_id)
    return place == 1


async def _keep_renewed(turn: ViewTurn) -> None:
    while True:
        await asyncio.sleep(_RENEW_SECONDS)
        try:
            await _renew(turn)
        except Exception:
            # The lease outlives a failed renewal; whether it lapsed is told as the turn is left.
            logger.warning("slack: the turn of view %s was not renewed", turn.view_id, exc_info=True)


async def _leave(turn: ViewTurn) -> bool:
    """Give the turn up; whether the ticket was still held."""
    return await _run(_LEAVE_LUA, turn.view_id, turn.ticket) == 1


async def _run(script: str, view_id: str, ticket: str, *more_keys: str) -> Any:
    keys = (_TURNS_KEY.format(view_id=view_id), _LEASES_KEY.format(view_id=view_id), *more_keys)
    async with open_redis() as redis:
        return await cast("Awaitable[Any]", redis.eval(script, len(keys), *keys, ticket, str(LEASE_SECONDS * 1000)))
