"""The durable ledger of sandbox sessions, held in Redis.

One namespace holds, on one Redis:

* a ROW per session, keyed by the ledger id the kit mints (:class:`SessionRow`);
* an INDEX entry per workspace key a row holds, naming that row, and the set of every row's id;
* a KEPT-DISKS entry per workspace key whose durable disks stand while no ``running`` or ``asleep``
  row holds them. A ``creating`` row may stand beside it, since its creator may stop at any moment.

Every change is one server-side script conditional on the facts it names. A ``creating`` row is
its claimant's (:mod:`~tai42_kit.sandbox.claims`): each write of the claimant compares the claim's
token, and only a lapsed claim is taken from it. A row with no claim is written on the row as read:
its state unwritten since, its TTL for a touch, or its expiry too for an end that goes by it.

Each end in flight of a ``running`` row's compute, a verb's or the create's that wrote the row, holds
its own entry on the row, ``ending:<token>``, until its instant of the Redis server's clock: a write
that takes the row out of ``running`` drops every entry, and an end that finishes without one ends
its own. An entry its end could not end, or one a worker left as it died, passes at its instant. The
entries refuse no verb; a write asked to heed them leaves the row alone while any is live, which is
at most the bound the end gave. A row and its index entry come and go in one script, and the
kept-disks entry changes in the script that makes it true or false. The prepared environments' rows
are :mod:`~tai42_kit.sandbox.environment_ledger`'s, over the same :class:`LedgerStore`.

The module imports no Redis client at import time: the client is reached lazily, so a consumer
whose import graph excludes Redis may import it. Every Redis error propagates.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final, cast

from tai42_contract.sandbox import (
    SandboxDurability,
    SandboxIsolation,
    SandboxNetwork,
    SandboxSessionState,
    SandboxSleepCause,
)

from tai42_kit.clients.redis_text import redis_key_text
from tai42_kit.sandbox.claims import CLAIM_LUA, RENEW_SCRIPT, Claim

if TYPE_CHECKING:
    from redis.asyncio import Redis as AsyncRedis

    from tai42_kit.sandbox.settings import SandboxSettings

# A factory of a connected async client with ``decode_responses`` on.
LedgerClientFactory = Callable[[], AbstractAsyncContextManager["AsyncRedis"]]


def default_ledger_client(settings: SandboxSettings) -> AbstractAsyncContextManager[AsyncRedis]:
    """The kit's pooled client for the ledger's Redis, decoding responses."""
    from tai42_kit.clients import client_ctx
    from tai42_kit.clients.impl.redis import RedisClient

    return client_ctx(RedisClient, **{**settings.client_kwargs(), "decode_responses": True})


# The create's take: on a key no row holds it writes the ``creating`` row, its index entry and its
# claim; an ``asleep`` row it turns ``creating`` under the claim, recording the disks kept, and
# returns as it was. A ``creating`` or ``running`` row holds the key, and an ephemeral create over
# durable disks takes nothing.
_TAKE_FOR_CREATE_SCRIPT: Final[str] = (
    CLAIM_LUA
    + """
local holder = redis.call('get', KEYS[1])
local ephemeral = ARGV[5] == 'ephemeral'
if not holder then
  local kept = redis.call('exists', KEYS[2]) == 1
  if kept and ephemeral then return {'durable_disks', {}} end
  local row = ARGV[1] .. ARGV[2]
  redis.call('set', KEYS[1], ARGV[2])
  redis.call('sadd', KEYS[3], ARGV[2])
  redis.call('hset', row, 'updated_at', ARGV[6], unpack(ARGV, 7))
  set_claim(row, ARGV[3], ARGV[4])
  return {kept and 'adoption' or 'first', {}}
end
local row = ARGV[1] .. holder
if redis.call('hget', row, 'state') ~= 'asleep' then return {'held', {}} end
if ephemeral then return {'durable_disks', {}} end
local asleep = redis.call('hgetall', row)
redis.call('hset', row, 'state', 'creating', 'state_cause', '', 'state_detail', '', 'updated_at', ARGV[6])
set_claim(row, ARGV[3], ARGV[4])
redis.call('set', KEYS[2], '1')
return {'wake', asleep}
"""
)

_TAKE_LAPSED_CREATE_SCRIPT: Final[str] = (
    CLAIM_LUA
    + """
if redis.call('hget', KEYS[1], 'state') ~= 'creating' then return 'not_creating' end
if not lapsed(KEYS[1]) then return 'live' end
set_claim(KEYS[1], ARGV[1], ARGV[2])
return 'taken'
"""
)

# ``1`` where the row is ``creating`` under a claim that has not lapsed.
_CREATE_IN_FLIGHT_SCRIPT: Final[str] = (
    CLAIM_LUA
    + """
if redis.call('hget', KEYS[1], 'state') ~= 'creating' or lapsed(KEYS[1]) then return 0 end
return 1
"""
)

_RECORD_KEPT_DISKS_SCRIPT: Final[str] = (
    CLAIM_LUA
    + """
if not holds(KEYS[1], ARGV[1]) then return 0 end
redis.call('set', KEYS[2], '1')
set_claim(KEYS[1], ARGV[1], ARGV[2])
return 1
"""
)

# The claimant's write that leaves the row ``running`` or ``asleep``: the row holds its disks from
# here, so the claim and the kept-disks entry go with it.
_SETTLE_SCRIPT: Final[str] = (
    CLAIM_LUA
    + """
if not holds(KEYS[1], ARGV[1]) then return 0 end
redis.call('hset', KEYS[1], unpack(ARGV, 2))
end_claim(KEYS[1])
redis.call('del', KEYS[2])
return 1
"""
)

_REMOVE_ROW_LUA: Final[str] = """
local function remove_row(row, index, rows, id)
  redis.call('del', row, index)
  redis.call('srem', rows, id)
end
"""

_REMOVE_CLAIMED_SCRIPT: Final[str] = (
    CLAIM_LUA
    + _REMOVE_ROW_LUA
    + """
if not holds(KEYS[1], ARGV[1]) then return 0 end
remove_row(KEYS[1], KEYS[2], KEYS[3], ARGV[2])
if ARGV[3] == '1' then redis.call('del', KEYS[4]) end
return 1
"""
)

# Both instants are ISO texts of UTC, whose order as texts is their order in time.
_TOUCH_SCRIPT: Final[str] = """
local row = redis.call('hmget', KEYS[1], 'ttl_seconds', 'expires_at')
if not row[1] then return 'gone' end
if row[1] ~= ARGV[1] then return 'changed' end
if row[2] < ARGV[2] then redis.call('hset', KEYS[1], 'expires_at', ARGV[2]) end
return 'written'
"""

_BEGIN_END_SCRIPT: Final[str] = (
    CLAIM_LUA
    + """
local row = redis.call('hmget', KEYS[1], 'state', 'updated_at', 'expires_at')
if not row[1] then return 'gone' end
if row[1] ~= 'running' then return row[1] end
if row[2] ~= ARGV[1] then return 'changed' end
if ARGV[4] == '1' and row[3] ~= ARGV[5] then return 'changed' end
redis.call('hset', KEYS[1], 'ending:' .. ARGV[3], string.format('%.0f', now_ms() + tonumber(ARGV[2])))
return 'written'
"""
)

_END_ENTRY_SCRIPT: Final[str] = """
return redis.call('hdel', KEYS[1], 'ending:' .. ARGV[1])
"""

# The entries of the ends in flight on a row: its fields named ``ending:<token>``, each its end's instant.
_ENDING_LUA: Final[str] = (
    CLAIM_LUA
    + """
local function is_entry(name) return string.sub(name, 1, 7) == 'ending:' end
local function ending(row)
  local now, fields = now_ms(), redis.call('hgetall', row)
  for i = 1, #fields, 2 do
    if is_entry(fields[i]) and tonumber(fields[i + 1]) > now then return true end
  end
  return false
end
local function drop_entries(row)
  for _, name in ipairs(redis.call('hkeys', row)) do
    if is_entry(name) then redis.call('hdel', row, name) end
  end
end
"""
)

_WRITE_ASLEEP_SCRIPT: Final[str] = (
    _ENDING_LUA
    + """
local row = redis.call('hmget', KEYS[1], 'state', 'updated_at')
if not row[1] then return 'gone' end
if row[1] ~= 'running' then return row[1] end
if row[2] ~= ARGV[1] then return 'changed' end
if ARGV[2] == '1' and ending(KEYS[1]) then return 'ending' end
redis.call('hset', KEYS[1], unpack(ARGV, 3))
drop_entries(KEYS[1])
return 'written'
"""
)

_REMOVE_ENDED_SCRIPT: Final[str] = (
    _ENDING_LUA
    + _REMOVE_ROW_LUA
    + """
local row = redis.call('hmget', KEYS[1], 'state', 'updated_at', 'durability')
if not row[1] then return 'gone' end
if row[1] == 'creating' then return 'creating' end
if row[2] ~= ARGV[1] then return 'changed' end
if ARGV[4] == '1' and ending(KEYS[1]) then return 'ending' end
remove_row(KEYS[1], KEYS[2], KEYS[3], ARGV[2])
if ARGV[3] == '1' then
  redis.call('del', KEYS[4])
elseif row[3] == 'persistent' then
  redis.call('set', KEYS[4], '1')
end
return 'written'
"""
)

_CLEAR_KEPT_DISKS_SCRIPT: Final[str] = """
local holder = redis.call('get', KEYS[1])
if holder then return holder end
redis.call('del', KEYS[2])
return ''
"""


class CreateOutcome(StrEnum):
    """What a create's take found on its workspace key."""

    # No row and no kept disks: the new row is written and the disks are to be made.
    FIRST = "first"
    # No row over kept disks: the new row is written and adopts them.
    ADOPTION = "adoption"
    # An ``asleep`` row, taken.
    WAKE = "wake"
    # A ``running`` or ``creating`` row holds the key; nothing was written.
    HELD = "held"
    # An ephemeral create over an ``asleep`` row or kept disks; nothing was written.
    DURABLE_DISKS = "durable_disks"


class LapsedTakeOutcome(StrEnum):
    """What the take of a ``creating`` row's lapsed claim found."""

    TAKEN = "taken"
    # The claim is live: a create in flight, or another worker's take.
    LIVE = "live"
    # The row is gone or no longer ``creating``.
    NOT_CREATING = "not_creating"


class ActOutcome(StrEnum):
    """What the write of an act on a row with no claim found."""

    WRITTEN = "written"
    GONE = "gone"
    # The row's state is not one the act writes on; nothing was written.
    ASLEEP = "asleep"
    CREATING = "creating"
    # What the write goes by was written again since the act read the row: its state, for a touch its
    # TTL or, for an end that goes by it, its expiry; nothing was written.
    CHANGED = "changed"
    # An end of the row's compute is in flight; nothing was written.
    ENDING = "ending"


@dataclass(frozen=True)
class SessionRow:
    """One session row of the ledger: the session's facts, and its spec less its ``env``, which is a credential."""

    id: str
    workspace_key: str
    state: SandboxSessionState
    durability: SandboxDurability
    # How an ``asleep`` row came to be so and what the recovery found; ``None`` in every other state.
    state_cause: SandboxSleepCause | None
    state_detail: str | None
    image: str | None
    cache_key: str | None
    spec_digest: str
    network: SandboxNetwork
    isolation: SandboxIsolation | None
    cpu: float | None
    memory_mb: int | None
    home_path: str
    ttl_seconds: int | None
    expires_at: str | None
    created_at: str
    workspace_path: str | None
    # The provider's own JSON object, which its handle is rebuilt from; ``None`` until a compute came up.
    provider_ref: dict[str, Any] | None
    labels: dict[str, str] = field(default_factory=dict)
    # Written by the ledger's scripts alone: the instant of the last write of the row's state, and the
    # claim of a ``creating`` row, its end in milliseconds of the Redis server's clock.
    updated_at: str | None = None
    claim: str | None = None
    claim_until: int | None = None

    def expires_at_datetime(self) -> datetime | None:
        """``expires_at`` as an instant, ``None`` with no TTL."""
        return None if self.expires_at is None else datetime.fromisoformat(self.expires_at)

    @classmethod
    def from_hash(cls, values: dict[str, str]) -> SessionRow:
        """Read a row from its stored hash."""
        cpu, memory_mb, ttl_seconds = values["cpu"], values["memory_mb"], values["ttl_seconds"]
        provider_ref, claim_until = values["provider_ref"], values.get("claim_until")
        return cls(
            id=values["id"],
            workspace_key=values["workspace_key"],
            state=cast("SandboxSessionState", values["state"]),
            durability=cast("SandboxDurability", values["durability"]),
            state_cause=cast("SandboxSleepCause | None", values["state_cause"] or None),
            state_detail=values["state_detail"] or None,
            image=values["image"] or None,
            cache_key=values["cache_key"] or None,
            spec_digest=values["spec_digest"],
            network=cast("SandboxNetwork", values["network"]),
            isolation=cast("SandboxIsolation | None", values["isolation"] or None),
            cpu=float(cpu) if cpu else None,
            memory_mb=int(memory_mb) if memory_mb else None,
            home_path=values["home_path"],
            ttl_seconds=int(ttl_seconds) if ttl_seconds else None,
            expires_at=values["expires_at"] or None,
            created_at=values["created_at"],
            workspace_path=values["workspace_path"] or None,
            provider_ref=json.loads(provider_ref) if provider_ref else None,
            labels=json.loads(values["labels"]),
            updated_at=values["updated_at"],
            claim=values.get("claim"),
            claim_until=None if claim_until is None else int(claim_until),
        )

    def to_fields(self) -> list[str]:
        """The row as the field/value list a script writes, less the fields the scripts alone write."""
        return flat_fields(
            {
                "id": self.id,
                "workspace_key": self.workspace_key,
                "state": self.state,
                "durability": self.durability,
                "state_cause": self.state_cause,
                "state_detail": self.state_detail,
                "image": self.image,
                "cache_key": self.cache_key,
                "spec_digest": self.spec_digest,
                "network": self.network,
                "isolation": self.isolation,
                "cpu": self.cpu,
                "memory_mb": self.memory_mb,
                "home_path": self.home_path,
                "ttl_seconds": self.ttl_seconds,
                "expires_at": self.expires_at,
                "created_at": self.created_at,
                "workspace_path": self.workspace_path,
                "provider_ref": None if self.provider_ref is None else json.dumps(self.provider_ref, sort_keys=True),
                "labels": json.dumps(self.labels, sort_keys=True),
            }
        )


def flat_fields(values: dict[str, object]) -> list[str]:
    """A field map as the flat list a script's ``hset`` takes, ``None`` stored as the empty string."""
    flat: list[str] = []
    for name, value in values.items():
        flat.extend((name, "" if value is None else str(value)))
    return flat


@dataclass(frozen=True)
class CreateTake:
    """A create's take: its outcome and, where it took, the row as the take found it.

    That is the new row as given or, at a wake, the ``asleep`` row :meth:`SessionLedger.put_back_asleep`
    restores; ``None`` where nothing was taken.
    """

    outcome: CreateOutcome
    row: SessionRow | None


class LedgerStore:
    """The ledger's Redis: its namespace, its client and the scripts every module of the ledger runs."""

    def __init__(self, *, settings: Callable[[], SandboxSettings], client: LedgerClientFactory | None = None) -> None:
        """Bind the store to the settings accessor naming its Redis and namespace, and an optional client seam."""
        self._settings = settings
        self._client_factory = client

    @contextlib.asynccontextmanager
    async def client(self) -> AsyncIterator[AsyncRedis]:
        """A connected client for the ledger's Redis."""
        factory = self._client_factory
        cm = factory() if factory is not None else _module_default_client(self._settings())
        async with cm as redis:
            yield redis

    def key(self, *parts: str) -> str:
        """The namespaced key of ``parts`` joined by ``:``."""
        return self._settings().key_prefix + ":".join(parts)

    async def eval(self, script: str, keys: Sequence[str], args: Sequence[str]) -> Any:
        """Run ``script`` over ``keys`` and ``args``."""
        async with self.client() as redis:
            return await cast("Any", redis.eval(script, len(keys), *keys, *args))

    async def renew(self, row_key: str, claim: Claim) -> bool:
        """Renew ``claim`` on the row stored at ``row_key``; whether it is still the caller's."""
        return int(await self.eval(RENEW_SCRIPT, [row_key], [claim.token, str(claim.timeout_ms)])) == 1

    async def read_hashes(self, members_key: str, hash_key: Callable[[str], str]) -> list[tuple[str, dict[str, str]]]:
        """The hash of each member of the set ``members_key``, by member in sorted order; a member with none is skipped.

        Two round trips: the set's members, then every hash in one pipeline.
        """
        async with self.client() as redis:
            members = sorted(await cast("Any", redis.smembers(members_key)))
            if not members:
                return []
            async with redis.pipeline(transaction=False) as pipe:
                for member in members:
                    pipe.hgetall(hash_key(member))
                hashes: list[dict[str, str]] = await pipe.execute()
        return [(member, values) for member, values in zip(members, hashes, strict=True) if values]


def _module_default_client(settings: SandboxSettings) -> AbstractAsyncContextManager[AsyncRedis]:
    # Read through the module so a test that patches ``default_ledger_client`` reaches every store.
    return default_ledger_client(settings)


class SessionLedger:
    """The session rows, the workspace index and the kept-disks entries."""

    def __init__(self, store: LedgerStore, *, now: Callable[[], datetime]) -> None:
        """Bind the ledger to its store and the kit's clock, which ``updated_at`` is written by."""
        self._store = store
        self._now = now

    def _row_key(self, row_id: str) -> str:
        return self._store.key("session", row_id)

    def _index_key(self, workspace_key: str) -> str:
        return self._store.key("workspace", workspace_key)

    def _kept_key(self, workspace_key: str) -> str:
        return self._store.key("kept", workspace_key)

    def _rows_key(self) -> str:
        return self._store.key("sessions")

    def _removal_keys(self, row: SessionRow) -> list[str]:
        return [
            self._row_key(row.id),
            self._index_key(row.workspace_key),
            self._rows_key(),
            self._kept_key(row.workspace_key),
        ]

    def stamp(self) -> str:
        """The instant of the kit's clock a write of a row's state records as its ``updated_at``."""
        return self._now().isoformat()

    # -- reads ---------------------------------------------------------------

    async def read_row(self, row_id: str) -> SessionRow | None:
        """The row ``row_id``, or ``None`` where the ledger holds none."""
        async with self._store.client() as redis:
            values = await cast("Any", redis.hgetall(self._row_key(row_id)))
        return SessionRow.from_hash(values) if values else None

    async def read_workspace_row(self, workspace_key: str) -> SessionRow | None:
        """The row holding ``workspace_key``, or ``None`` where none does."""
        async with self._store.client() as redis:
            row_id = await redis_key_text(redis, self._index_key(workspace_key))
        return None if row_id is None else await self.read_row(row_id)

    async def create_in_flight(self, row_id: str) -> bool:
        """Whether the row ``row_id`` is ``creating`` under a claim that has not lapsed."""
        return int(await self._store.eval(_CREATE_IN_FLIGHT_SCRIPT, [self._row_key(row_id)], [])) == 1

    async def list_rows(self) -> list[SessionRow]:
        """Every row of the ledger."""
        rows = await self._store.read_hashes(self._rows_key(), self._row_key)
        return [SessionRow.from_hash(values) for _row_id, values in rows]

    # -- the takes -----------------------------------------------------------

    async def take_for_create(self, row: SessionRow, claim: Claim) -> CreateTake:
        """Take ``row.workspace_key`` for a create of the ``creating`` ``row``: write it, or wake the ``asleep`` one."""
        outcome, asleep = await self._store.eval(
            _TAKE_FOR_CREATE_SCRIPT,
            [self._index_key(row.workspace_key), self._kept_key(row.workspace_key), self._rows_key()],
            [
                self._row_key(""),
                row.id,
                claim.token,
                str(claim.timeout_ms),
                row.durability,
                self.stamp(),
                *row.to_fields(),
            ],
        )
        found = CreateOutcome(outcome)
        if found is CreateOutcome.WAKE:
            return CreateTake(found, SessionRow.from_hash(dict(zip(asleep[::2], asleep[1::2], strict=True))))
        return CreateTake(found, row if found in (CreateOutcome.FIRST, CreateOutcome.ADOPTION) else None)

    async def take_lapsed_create(self, row_id: str, claim: Claim) -> LapsedTakeOutcome:
        """Take the ``creating`` row ``row_id`` from a claimant whose claim lapsed."""
        return LapsedTakeOutcome(
            await self._store.eval(
                _TAKE_LAPSED_CREATE_SCRIPT, [self._row_key(row_id)], [claim.token, str(claim.timeout_ms)]
            )
        )

    # -- a claimant's writes: each ``False``, nothing written, where the claim is no longer the caller's

    async def renew(self, row_id: str, claim: Claim) -> bool:
        """Renew ``claim`` on the row ``row_id``."""
        return await self._store.renew(self._row_key(row_id), claim)

    async def lapse(self, row_id: str, claim: Claim) -> bool:
        """End ``claim`` on the ``creating`` row ``row_id`` now: the row stays, its claim lapsed."""
        return int(await self._store.eval(RENEW_SCRIPT, [self._row_key(row_id)], [claim.token, "0"])) == 1

    async def record_kept_disks(self, row: SessionRow, claim: Claim) -> bool:
        """Record that the durable disks of ``row``'s key stand, and renew ``claim``."""
        result = await self._store.eval(
            _RECORD_KEPT_DISKS_SCRIPT,
            [self._row_key(row.id), self._kept_key(row.workspace_key)],
            [claim.token, str(claim.timeout_ms)],
        )
        return int(result) == 1

    async def write_running(self, row: SessionRow, claim: Claim, *, updated_at: str) -> bool:
        """Write the ``running`` ``row`` whole at ``updated_at``, ending ``claim`` and the key's kept-disks entry.

        The caller makes ``updated_at`` (:meth:`stamp`) before the write, so it knows the row it wrote
        though the write's answer is lost.
        """
        return await self._settle(row, claim, row.to_fields(), updated_at=updated_at)

    async def put_back_asleep(self, row: SessionRow, claim: Claim) -> bool:
        """Put the row of a failed wake back as its take found it, ending ``claim`` and the key's kept-disks entry."""
        return await self._settle(
            row,
            claim,
            flat_fields({"state": "asleep", "state_cause": row.state_cause, "state_detail": row.state_detail}),
            updated_at=self.stamp(),
        )

    async def _settle(self, row: SessionRow, claim: Claim, fields: list[str], *, updated_at: str) -> bool:
        result = await self._store.eval(
            _SETTLE_SCRIPT,
            [self._row_key(row.id), self._kept_key(row.workspace_key)],
            [claim.token, "updated_at", updated_at, *fields],
        )
        return int(result) == 1

    async def remove_claimed(self, row: SessionRow, claim: Claim, *, disks_removed: bool) -> bool:
        """Remove the ``creating`` ``row``; the kept-disks entry goes where ``disks_removed``, else it is left as is."""
        result = await self._store.eval(
            _REMOVE_CLAIMED_SCRIPT, self._removal_keys(row), [claim.token, row.id, "1" if disks_removed else "0"]
        )
        return int(result) == 1

    # -- the writes on a row with no claim -----------------------------------

    async def touch(self, row: SessionRow, *, expires_at: str) -> ActOutcome:
        """Move the expiry of ``row``, which has a TTL, to ``expires_at``, a later one left as it stands.

        Written in any state, where the row's TTL is still the one read.
        """
        return ActOutcome(
            await self._store.eval(_TOUCH_SCRIPT, [self._row_key(row.id)], [str(row.ttl_seconds), expires_at])
        )

    async def begin_end(
        self, row: SessionRow, *, token: str, timeout_seconds: float, unless_moved: bool = False
    ) -> ActOutcome:
        """Write the entry ``token`` of an end of the ``running`` ``row``'s compute, live for ``timeout_seconds``.

        Written where the row's state is unwritten since ``row`` was read and, with ``unless_moved``,
        its expiry too. The caller makes ``token`` before the write, so it can end its entry though
        the write's answer is lost.
        """
        return ActOutcome(
            await self._store.eval(
                _BEGIN_END_SCRIPT,
                [self._row_key(row.id)],
                [
                    str(row.updated_at),
                    str(int(timeout_seconds * 1000)),
                    token,
                    "1" if unless_moved else "0",
                    row.expires_at or "",
                ],
            )
        )

    async def end_entry(self, row_id: str, token: str) -> bool:
        """End the entry ``token`` of the row ``row_id`` and nothing else; ``False`` where the row holds none.

        The row's state, its ``updated_at`` and every other end's entry stay as they are.
        """
        return int(await self._store.eval(_END_ENTRY_SCRIPT, [self._row_key(row_id)], [token])) == 1

    async def write_asleep(
        self, row: SessionRow, *, cause: SandboxSleepCause, detail: str | None = None, unless_ending: bool = False
    ) -> ActOutcome:
        """Write the ``running`` ``row`` ``asleep`` with its ``cause`` and ``detail``.

        Written where the row's state is unwritten since ``row`` was read, so a session slept and
        woken in between is :attr:`ActOutcome.CHANGED`; a touch is no such write. With
        ``unless_ending`` a row with a live entry of an end is :attr:`ActOutcome.ENDING`. Every
        end's entry goes with the write.
        """
        fields = {"state": "asleep", "state_cause": cause, "state_detail": detail, "updated_at": self.stamp()}
        return ActOutcome(
            await self._store.eval(
                _WRITE_ASLEEP_SCRIPT,
                [self._row_key(row.id)],
                [str(row.updated_at), "1" if unless_ending else "0", *flat_fields(fields)],
            )
        )

    async def remove_ended(self, row: SessionRow, *, disks_removed: bool, unless_ending: bool = False) -> ActOutcome:
        """Remove the ``running`` or ``asleep`` ``row`` whose compute ended, on the conditions of :meth:`write_asleep`.

        The key's kept-disks entry goes where ``disks_removed``; else a persistent row's disks are
        recorded kept.
        """
        return ActOutcome(
            await self._store.eval(
                _REMOVE_ENDED_SCRIPT,
                self._removal_keys(row),
                [str(row.updated_at), row.id, "1" if disks_removed else "0", "1" if unless_ending else "0"],
            )
        )

    async def clear_kept_disks(self, workspace_key: str) -> str | None:
        """Clear the kept-disks entry of a key no row holds; else leave it and return the holding row's id."""
        holder = await self._store.eval(
            _CLEAR_KEPT_DISKS_SCRIPT, [self._index_key(workspace_key), self._kept_key(workspace_key)], []
        )
        return holder or None
