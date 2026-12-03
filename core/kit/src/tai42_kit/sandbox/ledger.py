"""The durable ledger of sandbox sessions, held in Redis.

One namespace holds, on one Redis:

* a ROW per session, keyed by the ledger id the kit mints: its workspace key, state
  (``creating | running | asleep``), how an ``asleep`` row came to be so and what the recovery
  found (``state_cause``, ``state_detail``), durability, spec digest, prepared-environment key,
  TTL, expiry, labels, workspace path, holder (the token of the ``creating`` claim while the
  row is ``creating``, empty in every other state), create id (the token of the create whose
  fenced write last made the row ``running``, empty until one has) and object descriptor (the
  provider's own id of the compute that create made, empty until one has);
* an ENTRY per workspace key, naming the row that holds the key;
* the key's HOLD (:mod:`~tai42_kit.sandbox.claims`): the ``creating`` claim or an act's take,
  one at a time, each over work in flight.

Every change of a key's row is one server-side script conditional on the facts its actor read,
fenced by the hold's token; a row is removed by nothing but the one release script, whose modes
are ``write``, ``remove`` and ``keep``; a take's abort is any of them run with the replaced hold
restored. The module
imports no Redis client at import time: the client is reached lazily, so a consumer whose import
graph excludes Redis may import it. Every Redis error propagates.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from tai42_contract.sandbox import SandboxDurability, SandboxSessionState, SandboxSleepCause

from tai42_kit.sandbox.claims import Hold, HoldKind

if TYPE_CHECKING:
    from redis.asyncio import Redis as AsyncRedis

    from tai42_kit.sandbox.settings import SandboxSettings

# What a release does to the key's row: write its fields, remove it with the key's entry, or keep it.
ReleaseMode = Literal["write", "remove", "keep"]

# A factory of a connected async client with ``decode_responses`` on.
LedgerClientFactory = Callable[[], AbstractAsyncContextManager["AsyncRedis"]]


def default_ledger_client(settings: SandboxSettings) -> AbstractAsyncContextManager[AsyncRedis]:
    """The kit's pooled client for the ledger's Redis, decoding responses."""
    from tai42_kit.clients import client_ctx
    from tai42_kit.clients.impl.redis import RedisClient

    return client_ctx(RedisClient, **{**settings.client_kwargs(), "decode_responses": True})


# The create's take: on a free key it writes the ``creating`` row, the key's entry and the claim;
# on a persistent ``asleep`` row a persistent create wakes it takes the claim and marks the row
# ``creating``, returning the cause and detail it cleared, which an abort writes back. Otherwise
# it reports the hold on the key, or the row's state.
_CREATE_TAKE_SCRIPT: Final[str] = """
local entry = redis.call('get', KEYS[1])
local hold = redis.call('get', KEYS[2])
if hold then return {'held', hold, entry or '', '', ''} end
if not entry then
  redis.call('set', KEYS[2], ARGV[3], 'PX', ARGV[4])
  redis.call('set', KEYS[1], ARGV[2])
  redis.call('hset', ARGV[1] .. ARGV[2], unpack(ARGV, 7))
  redis.call('sadd', KEYS[3], ARGV[2])
  return {'new', '', ARGV[2], '', ''}
end
local rowkey = ARGV[1] .. entry
local row = redis.call('hmget', rowkey, 'state', 'durability', 'state_cause', 'state_detail')
if row[1] == 'asleep' and row[2] == 'persistent' and ARGV[6] == '1' then
  redis.call('set', KEYS[2], ARGV[3], 'PX', ARGV[4])
  redis.call('hset', rowkey, 'state', 'creating', 'holder', ARGV[5], 'state_cause', '', 'state_detail', '')
  return {'wake', '', entry, row[3] or '', row[4] or ''}
end
return {'found', row[1] or '', entry, '', ''}
"""

# An act's take. On the bare key (no expected row) it holds a free key. On a row it holds the
# key where the row still holds the state, holder, create id and (where asked) expiry the actor read, over
# the hold kinds the act may take over (``none`` takes over none). It returns the hold it
# replaced and that hold's absolute expiry, which an abort writes back.
_TAKE_SCRIPT: Final[str] = """
local entry = redis.call('get', KEYS[1])
local hold = redis.call('get', KEYS[2])
local now = redis.call('time')
local now_ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
if ARGV[1] == '' then
  if entry then return {'row', entry, ''} end
  if hold then return {'held', hold, ''} end
  redis.call('set', KEYS[2], ARGV[7], 'PX', ARGV[8])
  return {'taken', '', '0'}
end
if entry ~= ARGV[1] then return {'changed', '', ''} end
local row = redis.call('hmget', KEYS[3], 'state', 'holder', 'expires_at', 'create_id')
if row[1] ~= ARGV[2] or row[2] ~= ARGV[3] or row[4] ~= ARGV[9] then return {'changed', '', ''} end
if ARGV[4] == '1' and row[3] ~= ARGV[5] then return {'changed', '', ''} end
local expire_at = '0'
if hold then
  local kind, token = string.match(hold, '^([^|]*)|(.*)$')
  local allowed = false
  for over in string.gmatch(ARGV[6], '[^,]+') do
    if over == kind then allowed = true end
  end
  if not allowed then return {'held', hold, ''} end
  if token ~= row[2] then return {'changed', '', ''} end
  local pttl = redis.call('pttl', KEYS[2])
  if pttl > 0 then expire_at = tostring(now_ms + pttl) end
end
redis.call('set', KEYS[2], ARGV[7], 'PX', ARGV[8])
return {'taken', hold or '', expire_at}
"""

# A release, fenced by the releaser's hold: ``write`` sets the row's fields, ``remove`` removes the
# row and the key's entry, ``keep`` changes no state. The hold is then dropped — or, where the
# release is a take's abort (any mode), the hold the take replaced is put back with its expiry, or
# none where the take found none or that expiry has passed.
_RELEASE_SCRIPT: Final[str] = """
if redis.call('get', KEYS[2]) ~= ARGV[1] then return 0 end
if ARGV[2] == 'write' then
  redis.call('hset', KEYS[3], unpack(ARGV, 6))
elseif ARGV[2] == 'remove' then
  redis.call('del', KEYS[3])
  if redis.call('get', KEYS[1]) == ARGV[3] then redis.call('del', KEYS[1]) end
  redis.call('srem', KEYS[4], ARGV[3])
end
local now = redis.call('time')
local now_ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
local expire_at = tonumber(ARGV[5])
if ARGV[4] ~= '' and expire_at > now_ms then
  redis.call('set', KEYS[2], ARGV[4], 'PX', expire_at - now_ms)
else
  redis.call('del', KEYS[2])
end
return 1
"""

# The renewal of a holder's claim: its own hold is extended, else it is ``lost``.
_RENEW_SCRIPT: Final[str] = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  redis.call('pexpire', KEYS[1], ARGV[2])
  return 'held'
end
return 'lost'
"""

# A write refreshing one field of a row, conditional on the facts a take is: the row in the
# state the field serves with no holder, on the create id the writer read. A hold on the key makes
# the writer wait.
_REFRESH_SCRIPT: Final[str] = """
if redis.call('get', KEYS[2]) then return 'wait' end
local row = redis.call('hmget', KEYS[1], 'state', 'holder', 'create_id')
if row[1] ~= ARGV[1] or (row[2] or '') ~= '' or row[3] ~= ARGV[4] then return 'gone' end
redis.call('hset', KEYS[1], ARGV[2], ARGV[3])
return 'ok'
"""


class TakeOutcome(StrEnum):
    """What a take found."""

    TAKEN = "taken"
    # The row no longer holds what the actor read: read again and decide again.
    CHANGED = "changed"
    # A hold over work in flight the act does not take: wait, then read again.
    HELD = "held"
    # A row holds a key the act asked free.
    ROW = "row"


class CreateOutcome(StrEnum):
    """What a create's take found."""

    NEW = "new"
    WAKE = "wake"
    HELD = "held"
    FOUND = "found"


@dataclass(frozen=True)
class SessionRow:
    """One session row of the ledger."""

    id: str
    workspace_key: str
    state: SandboxSessionState
    durability: SandboxDurability
    state_cause: SandboxSleepCause | None
    state_detail: str | None
    image: str | None
    cache_key: str | None
    spec_digest: str
    ttl_seconds: int | None
    expires_at: str | None
    created_at: str
    workspace_path: str | None
    home_path: str | None
    holder: str
    create_id: str
    object_descriptor: str
    labels: dict[str, str] = field(default_factory=dict)

    def expires_at_datetime(self) -> datetime | None:
        """``expires_at`` as an instant, ``None`` with no TTL."""
        return None if self.expires_at is None else datetime.fromisoformat(self.expires_at)

    @classmethod
    def from_hash(cls, values: dict[str, str]) -> SessionRow:
        """Read a row from its stored hash."""

        def _opt(name: str) -> str | None:
            value = values.get(name, "")
            return value or None

        ttl = _opt("ttl_seconds")
        return cls(
            id=values["id"],
            workspace_key=values["workspace_key"],
            state=cast("SandboxSessionState", values["state"]),
            durability=cast("SandboxDurability", values["durability"]),
            state_cause=cast("SandboxSleepCause | None", _opt("state_cause")),
            state_detail=_opt("state_detail"),
            image=_opt("image"),
            cache_key=_opt("cache_key"),
            spec_digest=values.get("spec_digest", ""),
            ttl_seconds=None if ttl is None else int(ttl),
            expires_at=_opt("expires_at"),
            created_at=values["created_at"],
            workspace_path=_opt("workspace_path"),
            home_path=_opt("home_path"),
            holder=values.get("holder", ""),
            create_id=values["create_id"],
            object_descriptor=values["object_descriptor"],
            labels=json.loads(values.get("labels") or "{}"),
        )

    def to_hash(self) -> dict[str, object]:
        """The row as the field map a release's ``write`` sets."""
        return {
            "id": self.id,
            "workspace_key": self.workspace_key,
            "state": self.state,
            "durability": self.durability,
            "state_cause": self.state_cause,
            "state_detail": self.state_detail,
            "image": self.image,
            "cache_key": self.cache_key,
            "spec_digest": self.spec_digest,
            "ttl_seconds": self.ttl_seconds,
            "expires_at": self.expires_at,
            "created_at": self.created_at,
            "workspace_path": self.workspace_path,
            "home_path": self.home_path,
            "holder": self.holder,
            "create_id": self.create_id,
            "object_descriptor": self.object_descriptor,
            "labels": json.dumps(self.labels, sort_keys=True),
        }

    def to_fields(self) -> list[str]:
        """The row as the flat field/value list a script writes."""
        return flat_fields(self.to_hash())


def flat_fields(values: dict[str, object]) -> list[str]:
    """A field map as the flat list a script's ``hset`` takes, ``None`` stored as the empty string."""
    flat: list[str] = []
    for name, value in values.items():
        flat.extend((name, "" if value is None else str(value)))
    return flat


@dataclass(frozen=True)
class TakeResult:
    """A take's outcome and, where it took, the hold it replaced and that hold's absolute expiry in ms.

    A create's take carries how it took (``new`` or ``wake``) and the row it took, and a wake the
    ``state_cause`` and ``state_detail`` it cleared.
    """

    outcome: TakeOutcome
    hold: Hold
    replaced: str = ""
    replaced_expire_at_ms: int = 0
    found: str = ""
    row_id: str = ""
    cleared_cause: str = ""
    cleared_detail: str = ""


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
    """The session rows, the key entries and the key holds."""

    def __init__(self, store: LedgerStore) -> None:
        """Bind the ledger to its store."""
        self._store = store

    def _row_key(self, row_id: str) -> str:
        return self._store.key("row", row_id)

    def _entry_key(self, workspace_key: str) -> str:
        return self._store.key("key", workspace_key)

    def _hold_key(self, workspace_key: str) -> str:
        return self._store.key("hold", workspace_key)

    def _rows_key(self) -> str:
        return self._store.key("rows")

    # -- reads ---------------------------------------------------------------

    async def read_row(self, row_id: str) -> SessionRow | None:
        """The row ``row_id``, or ``None`` where the ledger holds none."""
        async with self._store.client() as redis:
            values = await cast("Any", redis.hgetall(self._row_key(row_id)))
        return SessionRow.from_hash(values) if values else None

    async def read_key(self, workspace_key: str) -> tuple[SessionRow | None, Hold | None]:
        """The row holding ``workspace_key`` and the key's hold, each ``None`` where absent."""
        async with self._store.client() as redis:
            async with redis.pipeline(transaction=False) as pipe:
                pipe.get(self._entry_key(workspace_key))
                pipe.get(self._hold_key(workspace_key))
                row_id, hold_value = await pipe.execute()
            values = await cast("Any", redis.hgetall(self._row_key(row_id))) if row_id else {}
        row = SessionRow.from_hash(values) if values else None
        return row, (Hold.decode(hold_value) if hold_value else None)

    async def read_hold(self, workspace_key: str) -> Hold | None:
        """The hold on ``workspace_key``, or ``None``."""
        return await read_hold_at(self._store, self._hold_key(workspace_key))

    async def list_rows(self) -> list[SessionRow]:
        """Every row of the ledger."""
        rows = await self._store.read_hashes(self._rows_key(), self._row_key)
        return [SessionRow.from_hash(values) for _row_id, values in rows]

    # -- the create's take ---------------------------------------------------

    async def take_for_create(self, row: SessionRow, hold: Hold, *, timeout_ms: int, may_wake: bool) -> TakeResult:
        """Take ``row.workspace_key`` for a create: write ``row`` on a free key, or wake an ``asleep`` row."""
        result = await self._store.eval(
            _CREATE_TAKE_SCRIPT,
            [self._entry_key(row.workspace_key), self._hold_key(row.workspace_key), self._rows_key()],
            [
                self._row_key(""),
                row.id,
                hold.encode(),
                str(timeout_ms),
                hold.token,
                "1" if may_wake else "0",
                *row.to_fields(),
            ],
        )
        outcome, held, row_id, cause, detail = (str(part) for part in result)
        create_outcome = CreateOutcome(outcome)
        if create_outcome in (CreateOutcome.NEW, CreateOutcome.WAKE):
            return TakeResult(
                TakeOutcome.TAKEN,
                hold,
                found=create_outcome.value,
                row_id=row_id,
                cleared_cause=cause,
                cleared_detail=detail,
            )
        if create_outcome is CreateOutcome.HELD:
            return TakeResult(TakeOutcome.HELD, hold, replaced=held, row_id=row_id)
        return TakeResult(TakeOutcome.CHANGED, hold, found=held, row_id=row_id)

    # -- an act's take, release and abort -------------------------------------

    async def take(
        self,
        workspace_key: str,
        hold: Hold,
        *,
        timeout_ms: int,
        row: SessionRow | None,
        over: Sequence[HoldKind],
        expires_at: str | None = None,
        check_expires_at: bool = False,
    ) -> TakeResult:
        """Take ``workspace_key`` for an act.

        With ``row`` ``None`` the take is on the bare key and needs it free. With a row, the take
        needs the row still holding the state, holder and create id read (and ``expires_at`` where
        ``check_expires_at``), and takes over a hold only of the kinds ``over`` names.
        """
        result = await self._store.eval(
            _TAKE_SCRIPT,
            [
                self._entry_key(workspace_key),
                self._hold_key(workspace_key),
                self._row_key(row.id) if row is not None else self._row_key(""),
            ],
            [
                row.id if row is not None else "",
                row.state if row is not None else "",
                row.holder if row is not None else "",
                "1" if check_expires_at else "0",
                expires_at or "",
                ",".join(kind.value for kind in over) or "none",
                hold.encode(),
                str(timeout_ms),
                row.create_id if row is not None else "",
            ],
        )
        outcome, replaced, extra = (str(part) for part in result)
        take_outcome = TakeOutcome(outcome)
        if take_outcome is TakeOutcome.TAKEN:
            return TakeResult(take_outcome, hold, replaced=replaced, replaced_expire_at_ms=int(extra or "0"))
        return TakeResult(take_outcome, hold, replaced=replaced, found=extra)

    async def release(
        self,
        workspace_key: str,
        hold: Hold,
        *,
        row_id: str,
        mode: ReleaseMode,
        fields: dict[str, object] | None = None,
    ) -> bool:
        """Release ``hold`` fenced by its token: ``write`` the row's ``fields``, ``remove`` the row, or ``keep``.

        Returns whether the release wrote, ``False`` where the hold was no longer the releaser's.
        """
        return await self._release(workspace_key, hold, row_id=row_id, mode=mode, fields=fields)

    async def abort(
        self,
        workspace_key: str,
        taken: TakeResult,
        *,
        row_id: str,
        mode: ReleaseMode,
        fields: dict[str, object] | None = None,
    ) -> bool:
        """Hand the key back as the take found it, the hold the take replaced put back with its expiry.

        ``mode`` is the row's part: ``remove`` a row the take wrote, ``write`` its ``fields`` back, or ``keep`` it.
        """
        return await self._release(
            workspace_key,
            taken.hold,
            row_id=row_id,
            mode=mode,
            fields=fields,
            replaced=taken.replaced,
            replaced_expire_at_ms=taken.replaced_expire_at_ms,
        )

    async def _release(
        self,
        workspace_key: str,
        hold: Hold,
        *,
        row_id: str,
        mode: ReleaseMode,
        fields: dict[str, object] | None,
        replaced: str = "",
        replaced_expire_at_ms: int = 0,
    ) -> bool:
        result = await self._store.eval(
            _RELEASE_SCRIPT,
            [
                self._entry_key(workspace_key),
                self._hold_key(workspace_key),
                self._row_key(row_id),
                self._rows_key(),
            ],
            [hold.encode(), mode, row_id, replaced, str(replaced_expire_at_ms), *flat_fields(fields or {})],
        )
        return int(result) == 1

    async def renew(self, workspace_key: str, hold: Hold, *, timeout_ms: int) -> str:
        """Renew ``hold``: ``held`` or ``lost``."""
        return await renew_hold(self._store, self._hold_key(workspace_key), hold, timeout_ms=timeout_ms)

    async def refresh(self, row: SessionRow, *, state: str, name: str, value: str) -> str:
        """Write one field of ``row`` in ``state`` on its create id as read, with no hold on its key.

        Returns ``ok``, ``wait`` or ``gone``.
        """
        return str(
            await self._store.eval(
                _REFRESH_SCRIPT,
                [self._row_key(row.id), self._hold_key(row.workspace_key)],
                [state, name, value, row.create_id],
            )
        )


async def read_hold_at(store: LedgerStore, hold_key: str) -> Hold | None:
    """The hold stored at ``hold_key``, or ``None``."""
    async with store.client() as redis:
        value = await cast("Any", redis.get(hold_key))
    return Hold.decode(value) if value else None


async def renew_hold(store: LedgerStore, hold_key: str, hold: Hold, *, timeout_ms: int) -> str:
    """Renew ``hold`` stored at ``hold_key``: ``held`` or ``lost``."""
    return str(await store.eval(_RENEW_SCRIPT, [hold_key], [hold.encode(), str(timeout_ms)]))
