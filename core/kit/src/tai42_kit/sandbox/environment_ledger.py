"""The prepared environments' rows of the durable ledger.

One row per ``cache_key``, beside the set of every key: ``preparing`` under the claim of the one
worker that builds or removes the key's environment, or ``ready`` with what the provider's prepare made
and the instant of its last use. A key with no row, and one whose claim lapsed, is free. Every change is one
server-side script: a claimant's compares its claim's token, a use needs the row ``ready``, and the
take of a ``ready`` row needs it unused since the taker read it, so a use and a removal never cross.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final, Literal, cast

from tai42_kit.sandbox.claims import CLAIM_LUA, Claim
from tai42_kit.sandbox.ledger import LedgerStore
from tai42_kit.sandbox.provider_seam import ReadyEnvironment

EnvironmentState = Literal["preparing", "ready"]

_USE_SCRIPT: Final[str] = (
    CLAIM_LUA
    + """
local row = redis.call('hmget', KEYS[1], 'state', 'ref')
if row[1] == 'ready' then
  redis.call('hset', KEYS[1], 'last_used_at', ARGV[1])
  return {'ready', row[2]}
end
if not row[1] or lapsed(KEYS[1]) then return {'free', ''} end
return {'claimed', ''}
"""
)

# The take of a key: of a free one or, where a last use is given, of the ``ready`` row still at it.
_TAKE_SCRIPT: Final[str] = (
    CLAIM_LUA
    + """
local row = redis.call('hmget', KEYS[1], 'state', 'last_used_at')
if ARGV[4] ~= '' then
  if row[1] ~= 'ready' or row[2] ~= ARGV[4] then return 0 end
elseif row[1] == 'ready' or (row[1] and not lapsed(KEYS[1])) then
  return 0
end
redis.call('hdel', KEYS[1], 'ref', 'last_used_at')
redis.call('hset', KEYS[1], 'cache_key', ARGV[3], 'state', 'preparing')
set_claim(KEYS[1], ARGV[1], ARGV[2])
redis.call('sadd', KEYS[2], ARGV[3])
return 1
"""
)

_WRITE_READY_SCRIPT: Final[str] = (
    CLAIM_LUA
    + """
if not holds(KEYS[1], ARGV[1]) then return 0 end
redis.call('hset', KEYS[1], 'state', 'ready', 'ref', ARGV[2], 'last_used_at', ARGV[3])
end_claim(KEYS[1])
return 1
"""
)

_REMOVE_CLAIMED_SCRIPT: Final[str] = (
    CLAIM_LUA
    + """
if not holds(KEYS[1], ARGV[1]) then return 0 end
redis.call('del', KEYS[1])
redis.call('srem', KEYS[2], ARGV[2])
return 1
"""
)


class EnvironmentUseOutcome(StrEnum):
    """What a use of a ``cache_key`` found."""

    READY = "ready"
    # A live claim: the environment is being built or removed.
    CLAIMED = "claimed"
    # No row, or a ``preparing`` one whose claim lapsed.
    FREE = "free"


@dataclass(frozen=True)
class EnvironmentUse:
    """A use's outcome and, where the environment is ``ready``, what its prepare made and the last use it wrote."""

    outcome: EnvironmentUseOutcome
    environment: ReadyEnvironment | None
    last_used_at: str | None


@dataclass(frozen=True)
class EnvironmentRow:
    """One prepared environment's row: what made it and its last use while ``ready``, its claim while ``preparing``."""

    cache_key: str
    state: EnvironmentState
    environment: ReadyEnvironment | None
    last_used_at: str | None
    claim: str | None
    # Milliseconds of the Redis server's clock.
    claim_until: int | None

    @classmethod
    def from_hash(cls, values: dict[str, str]) -> EnvironmentRow:
        """Read a row from its stored hash."""
        claim_until = values.get("claim_until")
        ref = values.get("ref")
        return cls(
            cache_key=values["cache_key"],
            state=cast("EnvironmentState", values["state"]),
            environment=None if ref is None else _decoded(ref),
            last_used_at=values.get("last_used_at"),
            claim=values.get("claim"),
            claim_until=None if claim_until is None else int(claim_until),
        )


class EnvironmentLedger:
    """The prepared environments' rows, over the ledger's store."""

    def __init__(self, store: LedgerStore, *, now: Callable[[], datetime]) -> None:
        """Bind the ledger to its store and the kit's clock, which ``last_used_at`` is written by."""
        self._store = store
        self._now = now

    def _row_key(self, cache_key: str) -> str:
        return self._store.key("env", cache_key)

    def _rows_key(self) -> str:
        return self._store.key("envs")

    async def list_rows(self) -> list[EnvironmentRow]:
        """Every prepared environment's row."""
        rows = await self._store.read_hashes(self._rows_key(), self._row_key)
        return [EnvironmentRow.from_hash(values) for _cache_key, values in rows]

    async def use(self, cache_key: str) -> EnvironmentUse:
        """Move the last use of a ``ready`` environment and return what made it; in any other state write nothing."""
        used_at = self._now().isoformat()
        outcome, ref = await self._store.eval(_USE_SCRIPT, [self._row_key(cache_key)], [used_at])
        found = EnvironmentUseOutcome(outcome)
        if found is not EnvironmentUseOutcome.READY:
            return EnvironmentUse(found, environment=None, last_used_at=None)
        return EnvironmentUse(found, environment=_decoded(ref), last_used_at=used_at)

    async def take_free(self, cache_key: str, claim: Claim) -> bool:
        """Take ``cache_key`` where it has no row or its claim lapsed, leaving its row ``preparing``.

        Returns whether it took.
        """
        return await self._take(cache_key, claim, last_used_at="")

    async def take_unused(self, cache_key: str, claim: Claim, *, last_used_at: str) -> bool:
        """Take the ``ready`` row of ``cache_key`` still at the ``last_used_at`` read, leaving it ``preparing``.

        Returns whether it took.
        """
        return await self._take(cache_key, claim, last_used_at=last_used_at)

    async def _take(self, cache_key: str, claim: Claim, *, last_used_at: str) -> bool:
        result = await self._store.eval(
            _TAKE_SCRIPT,
            [self._row_key(cache_key), self._rows_key()],
            [claim.token, str(claim.timeout_ms), cache_key, last_used_at],
        )
        return int(result) == 1

    # -- a claimant's writes: each ``False``, nothing written, where the claim is no longer the caller's

    async def renew(self, cache_key: str, claim: Claim) -> bool:
        """Renew ``claim`` on the row of ``cache_key``."""
        return await self._store.renew(self._row_key(cache_key), claim)

    async def write_ready(self, cache_key: str, claim: Claim, *, environment: ReadyEnvironment) -> bool:
        """Write the environment ``ready`` as its prepare made it, used now, ending ``claim``."""
        result = await self._store.eval(
            _WRITE_READY_SCRIPT,
            [self._row_key(cache_key)],
            [claim.token, _encoded(environment), self._now().isoformat()],
        )
        return int(result) == 1

    async def remove_claimed(self, cache_key: str, claim: Claim) -> bool:
        """Remove the row of ``cache_key``."""
        result = await self._store.eval(
            _REMOVE_CLAIMED_SCRIPT, [self._row_key(cache_key), self._rows_key()], [claim.token, cache_key]
        )
        return int(result) == 1


def _encoded(environment: ReadyEnvironment) -> str:
    return json.dumps({"mount": environment.mount, "provider_ref": environment.provider_ref}, sort_keys=True)


def _decoded(stored: str) -> ReadyEnvironment:
    values = json.loads(stored)
    return ReadyEnvironment(mount=values["mount"], provider_ref=values["provider_ref"])
