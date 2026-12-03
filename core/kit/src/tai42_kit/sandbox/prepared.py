"""The prepared environments: prepared once per ``cache_key``, cached, and kept while used.

The ledger holds one row per ``cache_key`` — its state (``preparing | ready``), the provider's
ref and ``last_used_at`` — with the hold of the claims' one shape on the key: the ``preparing``
claim of the prepare that builds it, or the retention's claim of the reaper that removes it. A
hit on a ``ready`` row returns its ref without work and moves ``last_used_at``; a caller that
meets a hold waits and reads again; a lapsed ``preparing`` claim is taken over. A prepare that
fails hands the key back as its take found it and raises. Each reaper interval the retention
removes an environment whose ``last_used_at`` is older than the retention and whose key no
session row names.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final, Literal

from tai42_contract.sandbox import PreparedEnvironment, PreparedEnvironmentRef, SandboxError, SandboxSpecRejectedError

from tai42_kit.sandbox.claims import HOLD_WAIT_SECONDS, Hold, HoldKind, new_token, run_held, timeout_ms
from tai42_kit.sandbox.interval_acts import act_on_each
from tai42_kit.sandbox.ledger import LedgerStore, SessionLedger, read_hold_at, renew_hold

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox

logger = logging.getLogger(__name__)

# A hit: a ``ready`` row with no hold moves ``last_used_at`` and returns its ref; a hold makes the
# caller wait; otherwise the row is ``absent`` or a ``preparing`` row whose claim ``lapsed``.
_HIT_SCRIPT: Final[str] = """
if redis.call('get', KEYS[2]) then return {'wait', ''} end
local row = redis.call('hmget', KEYS[1], 'state', 'ref')
if not row[1] then return {'absent', ''} end
if row[1] ~= 'ready' then return {'lapsed', ''} end
redis.call('hset', KEYS[1], 'last_used_at', ARGV[1])
return {'ready', row[2]}
"""

# A take of a ``cache_key``'s hold, conditional on the row the taker read: ``absent``, a
# ``preparing`` row whose claim ``lapsed``, or a ``ready`` row still at the ``last_used_at`` read.
# A prepare's take writes the row ``preparing``.
_TAKE_SCRIPT: Final[str] = """
if redis.call('get', KEYS[2]) then return 'held' end
local row = redis.call('hmget', KEYS[1], 'state', 'last_used_at')
if ARGV[3] == 'absent' then
  if row[1] then return 'changed' end
elseif ARGV[3] == 'lapsed' then
  if row[1] ~= 'preparing' then return 'changed' end
elseif row[1] ~= 'ready' or row[2] ~= ARGV[4] then
  return 'changed'
end
redis.call('set', KEYS[2], ARGV[1], 'PX', ARGV[2])
if ARGV[5] == 'prepare' then
  redis.call('hset', KEYS[1], 'cache_key', ARGV[6], 'state', 'preparing')
  redis.call('sadd', KEYS[3], ARGV[6])
end
return 'taken'
"""

# A release fenced by the holder's token: ``ready`` writes the ref and ``last_used_at``; ``remove``
# removes the row; ``keep`` changes nothing. The hold is dropped.
_RELEASE_SCRIPT: Final[str] = """
if redis.call('get', KEYS[2]) ~= ARGV[1] then return 0 end
if ARGV[2] == 'ready' then
  redis.call('hset', KEYS[1], 'state', 'ready', 'ref', ARGV[3], 'last_used_at', ARGV[4])
elseif ARGV[2] == 'remove' then
  redis.call('del', KEYS[1])
  redis.call('srem', KEYS[3], ARGV[5])
end
redis.call('del', KEYS[2])
return 1
"""

# What a release does to the row: write it ``ready``, remove it, or keep it.
PreparedReleaseMode = Literal["ready", "remove", "keep"]


class PreparedEnvironments:
    """The prepared-environment rows of the ledger and the verbs over them."""

    def __init__(self, store: LedgerStore, sessions: SessionLedger, *, now: Callable[[], datetime]) -> None:
        """Bind to the ledger's ``store``, its ``sessions`` (whose rows name keys) and the kit's clock."""
        self._store = store
        self._sessions = sessions
        self._now = now

    def _row_key(self, cache_key: str) -> str:
        return self._store.key("env", cache_key)

    def _hold_key(self, cache_key: str) -> str:
        return self._store.key("envhold", cache_key)

    def _envs_key(self) -> str:
        return self._store.key("envs")

    async def read_hold(self, cache_key: str) -> Hold | None:
        """The hold on ``cache_key``, or ``None``."""
        return await read_hold_at(self._store, self._hold_key(cache_key))

    def _keys(self, cache_key: str) -> list[str]:
        return [self._row_key(cache_key), self._hold_key(cache_key), self._envs_key()]

    async def _hit(self, cache_key: str) -> tuple[str, str]:
        state, ref = await self._store.eval(_HIT_SCRIPT, self._keys(cache_key), [self._now().isoformat()])
        return str(state), str(ref)

    async def _take(
        self, cache_key: str, hold: Hold, *, timeout: float, expect: str, last_used_at: str, act: str
    ) -> str:
        return str(
            await self._store.eval(
                _TAKE_SCRIPT,
                self._keys(cache_key),
                [hold.encode(), str(timeout_ms(timeout)), expect, last_used_at, act, cache_key],
            )
        )

    async def _release(
        self, cache_key: str, hold: Hold, *, mode: PreparedReleaseMode, ref: str = "", last_used_at: str = ""
    ) -> bool:
        result = await self._store.eval(
            _RELEASE_SCRIPT, self._keys(cache_key), [hold.encode(), mode, ref, last_used_at, cache_key]
        )
        return int(result) == 1

    async def use_for_create(self, ref: PreparedEnvironmentRef) -> None:
        """Move the ``last_used_at`` of the environment a create's spec names, waiting while it is held."""
        while True:
            state, _ = await self._hit(ref.cache_key)
            if state == "ready":
                return
            if state == "wait":
                await asyncio.sleep(HOLD_WAIT_SECONDS)
                continue
            raise SandboxSpecRejectedError(
                f"prepared_environment {ref.cache_key} is not prepared: prepare it before the create"
            )

    async def prepare(self, sandbox: ManagedSandbox, environment: PreparedEnvironment) -> PreparedEnvironmentRef:
        """Return the ref of ``environment``, prepared once under its ``preparing`` claim."""
        cache_key = environment.cache_key
        timeout = sandbox.sandbox_settings().prepare_timeout_seconds
        while True:
            state, ref = await self._hit(cache_key)
            if state == "ready":
                return PreparedEnvironmentRef(cache_key=cache_key, ref=ref)
            if state == "wait":
                await asyncio.sleep(HOLD_WAIT_SECONDS)
                continue
            hold = Hold(kind=HoldKind.PREPARE, token=new_token())
            taken = await self._take(cache_key, hold, timeout=timeout, expect=state, last_used_at="", act="prepare")
            if taken == "held":
                await asyncio.sleep(HOLD_WAIT_SECONDS)
                continue
            if taken == "changed":
                continue
            return await self._build(sandbox, environment, hold, found=state, timeout=timeout)

    def _renewal(self, cache_key: str, hold: Hold, *, timeout: float) -> Callable[[], Awaitable[bool]]:
        async def _renew() -> bool:
            return (
                await renew_hold(self._store, self._hold_key(cache_key), hold, timeout_ms=timeout_ms(timeout)) == "held"
            )

        return _renew

    async def _build(
        self, sandbox: ManagedSandbox, environment: PreparedEnvironment, hold: Hold, *, found: str, timeout: float
    ) -> PreparedEnvironmentRef:
        cache_key = environment.cache_key
        what = f"the prepare of {cache_key}"

        async def _prepare() -> PreparedEnvironmentRef:
            made = await sandbox._prepare_environment(environment)
            if made.cache_key != cache_key:
                await sandbox._remove_prepared_environment(made)
                raise SandboxError(f"the provider prepared {made.cache_key} for the definition {cache_key}")
            return made

        made = await run_held(
            _prepare,
            renew=self._renewal(cache_key, hold, timeout=timeout),
            release=lambda prepared: self._release(
                cache_key, hold, mode="ready", ref=prepared.ref, last_used_at=self._now().isoformat()
            ),
            abort=lambda: self._release(cache_key, hold, mode="remove" if found == "absent" else "keep"),
            discard=sandbox._remove_prepared_environment,
            timeout_seconds=timeout,
            what=what,
        )
        logger.info("sandbox prepared environment %s ready as %s", cache_key, made.ref)
        return made

    async def list_ready(self) -> list[PreparedEnvironmentRef]:
        """The prepared environments that are ``ready``."""
        refs: list[PreparedEnvironmentRef] = []
        for cache_key, row in await self._rows():
            if row.get("state") == "ready":
                refs.append(PreparedEnvironmentRef(cache_key=cache_key, ref=row["ref"]))
        return refs

    async def _rows(self) -> list[tuple[str, dict[str, str]]]:
        return await self._store.read_hashes(self._envs_key(), self._row_key)

    async def remove_expired(self, sandbox: ManagedSandbox) -> list[str]:
        """Remove each ``ready`` environment past the retention that no session row names; return their keys."""
        settings = sandbox.sandbox_settings()
        horizon = self._now() - timedelta(seconds=settings.prepared_environment_retention_seconds)
        named = {row.cache_key for row in await self._sessions.list_rows() if row.cache_key}
        expired = [
            (cache_key, row)
            for cache_key, row in await self._rows()
            if row.get("state") == "ready"
            and cache_key not in named
            and (last_used_at := row.get("last_used_at", ""))
            and datetime.fromisoformat(last_used_at) < horizon
        ]

        async def _remove_one(item: tuple[str, dict[str, str]], removed: list[str]) -> None:
            cache_key, row = item
            if await self._remove(sandbox, cache_key, row, timeout=settings.create_timeout_seconds):
                removed.append(cache_key)

        return await act_on_each(
            expired, _remove_one, label=lambda item: f"the retention's removal of {item[0]}", what="sandbox retention"
        )

    async def _remove(self, sandbox: ManagedSandbox, cache_key: str, row: dict[str, str], *, timeout: float) -> bool:
        """Remove one environment under the retention's claim, taken on the ``last_used_at`` read; whether it took."""
        hold = Hold(kind=HoldKind.RETENTION, token=new_token())
        taken = await self._take(
            cache_key, hold, timeout=timeout, expect="ready", last_used_at=row.get("last_used_at", ""), act="retain"
        )
        if taken != "taken":
            return False
        ref = PreparedEnvironmentRef(cache_key=cache_key, ref=row["ref"])
        await run_held(
            lambda: sandbox._remove_prepared_environment(ref),
            renew=self._renewal(cache_key, hold, timeout=timeout),
            release=lambda _: self._release(cache_key, hold, mode="remove"),
            abort=lambda: self._release(cache_key, hold, mode="keep"),
            timeout_seconds=timeout,
            what=f"the retention's removal of {cache_key}",
        )
        return True
