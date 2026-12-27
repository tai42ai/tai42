"""The Redis-backed tool-run store: every key shape and the record read/write operations."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from tai42_contract.doors import MissingDoorContextError

from tai42_skeleton.utils.finite_json import finite_json

from .models import _RUNNING

if TYPE_CHECKING:
    from tai42_contract.states import StateContext

# Atomic compare-and-set terminal write. ``lost`` is one-way: a reader that finds
# a still-``running`` record whose liveness key has expired writes ``lost``, and
# the supervisor's own terminal write (``succeeded``/``failed``) must never
# overwrite it — nor may a late ``lost`` clobber a terminal the supervisor just
# wrote. Both writes go through this script, which transitions the record ONLY
# while its stored ``status`` is still ``running``, making the read-decide-write
# one atomic server-side step (a Python read-then-write across two awaits could
# interleave with the other writer).
#   KEYS[1] = run_key  # noqa: ERA001 (Lua param docs)
#   ARGV[1] = record TTL (seconds); ARGV[2..] = HSET field/value pairs
_TERMINAL_CAS_LUA = """
-- tool_runs:terminal-cas
if redis.call('HGET', KEYS[1], 'status') ~= 'running' then return 0 end
redis.call('HSET', KEYS[1], unpack(ARGV, 2))
redis.call('EXPIRE', KEYS[1], ARGV[1])
return 1
"""


class ToolRunStore:
    """Every tool-run key shape and the read/write operations behind one class.

    Operations take the redis client as an argument; each caller opens it from
    the tool-runs settings via ``client_ctx(RedisClient, tool_runs_settings().redis)``. Loud
    by contract — no swallowed errors, no silent fallback.
    """

    def __init__(self, key_prefix: str) -> None:
        """Bind the store to ``key_prefix``, which namespaces every key it builds."""
        self._p = key_prefix

    # -- key shapes ----------------------------------------------------------

    def run_key(self, run_id: str) -> str:
        """The record hash key for ``run_id``."""
        return f"{self._p}run:{run_id}"

    def liveness_key(self, run_id: str) -> str:
        """The liveness key for ``run_id``, present while the run's supervisor is alive."""
        return f"{self._p}live:{run_id}"

    def recent_key(self, tool_name: str, key: str | None = None) -> str:
        """The recent-runs index key for ``tool_name``.

        With ``key`` given, the PER-KEY index ``recent:{key}:{tool_name}`` a restricted key
        reads (its own complete window); without it, the shared ``recent:{tool_name}`` index
        an unrestricted caller reads.
        """
        if key is None:
            return f"{self._p}recent:{tool_name}"
        return f"{self._p}recent:{key}:{tool_name}"

    # -- writes --------------------------------------------------------------

    async def create_run(
        self,
        r: Any,
        run_id: str,
        tool_name: str,
        started_at: str,
        score: float,
        *,
        result_ttl_seconds: int,
        liveness_ttl_seconds: int,
        recent_runs_limit: int,
        principal: str | None = None,
        key: str | None = None,
        arguments: dict[str, Any] | None = None,
        extras: Mapping[str, Any] | None = None,
        state_context: StateContext | None = None,
        crash_resume: bool = False,
    ) -> None:
        """Persist a new ``running`` record, prime its liveness key, and index it in the recent-runs ZSET.

        Trims the ZSET to the newest ``recent_runs_limit`` members. The liveness key carries
        ``liveness_ttl_seconds``; the record hash and the index outlive it by ``result_ttl_seconds``,
        so a tool that stops being run eventually drops its index.

        ``principal`` is the account the run acts as and ``key`` the minted key it acts as
        (``None`` on an account-bound run); each present one is stamped onto the record. Where
        a key acted the run id is also pushed onto the per-key index
        ``recent:{key}:{tool_name}`` (its own bound/TTL, mirroring the shared index), so a
        restricted key's list reads a complete window other identities' volume can never
        truncate (each key is its own island). A caller with no bound identity leaves both
        absent and writes only the shared index.

        None of the writes branches on a prior result, so they are all issued in ONE
        pipeline (a single round trip) rather than sequentially.
        """
        run_key = self.run_key(run_id)
        recent_key = self.recent_key(tool_name)
        record: dict[str, str] = {"tool_name": tool_name, "status": _RUNNING, "started_at": started_at}
        if principal is not None:
            record["principal"] = principal
        if key is not None:
            record["key"] = key
        # Crash-resume seam: a run whose registration declared the generic crash-resume
        # flag persists its ``arguments`` and door ``extras`` (both JSON), a generic
        # ``crash_resume`` marker, and — when the fire ran under a named subject — the
        # ambient ``state_context`` (JSON), so the liveness→lost reconciler can replay it
        # FROM SCRATCH under the principal's current live grants AND under the same door
        # context the fire ran under: the re-drive's park indexes where the original's would
        # have. An un-flagged run stores none of them, writing only the base record; a
        # flagged run with no door context is refused, since its re-drive would run under the
        # reconciling reader's. Arguments and
        # extras are stored raw (not masked) because a from-scratch replay must fire the
        # exact recorded input — a warm-started run re-driven without its ``extras`` would
        # re-run the work its author pre-filled.
        if crash_resume:
            record["crash_resume"] = "1"
            record["arguments"] = finite_json(arguments or {}, f"the arguments of tool {tool_name!r}")
            record["extras"] = finite_json(dict(extras or {}), f"the extras of tool {tool_name!r}")
            if state_context is None:
                raise MissingDoorContextError(f"a crash-resume tool run of {tool_name!r}")
            record["state_context"] = json.dumps(state_context.model_dump(mode="json"))
        pipe = r.pipeline()
        pipe.hset(run_key, mapping=record)
        pipe.zadd(recent_key, {run_id: score})
        # Trim to the newest N: rank 0..-(limit+1) is every member older than the
        # newest ``limit`` (lowest-scored first), removed in one call.
        pipe.zremrangebyrank(recent_key, 0, -(recent_runs_limit + 1))
        if key is not None:
            # The per-key index mirrors the shared index's shape exactly (same bound) so a
            # restricted key's own window stays complete.
            key_index = self.recent_key(tool_name, key)
            pipe.zadd(key_index, {run_id: score})
            pipe.zremrangebyrank(key_index, 0, -(recent_runs_limit + 1))
        self._keep_alive(
            pipe,
            run_id,
            tool_name=tool_name,
            key=key,
            result_ttl_seconds=result_ttl_seconds,
            liveness_ttl_seconds=liveness_ttl_seconds,
        )
        await pipe.execute()

    def _keep_alive(
        self,
        pipe: Any,
        run_id: str,
        *,
        tool_name: str,
        key: str | None,
        result_ttl_seconds: int,
        liveness_ttl_seconds: int,
    ) -> None:
        """Queue on ``pipe`` a fresh life for a running run's liveness key, record and index entries.

        The record and the indexes outlive the liveness key by ``result_ttl_seconds``.
        """
        life = liveness_ttl_seconds + result_ttl_seconds
        pipe.set(self.liveness_key(run_id), "1", ex=liveness_ttl_seconds)
        pipe.expire(self.run_key(run_id), life)
        pipe.expire(self.recent_key(tool_name), life)
        if key is not None:
            pipe.expire(self.recent_key(tool_name, key), life)

    async def refresh_liveness(
        self,
        r: Any,
        run_id: str,
        *,
        tool_name: str,
        key: str | None,
        result_ttl_seconds: int,
        liveness_ttl_seconds: int,
    ) -> None:
        """Renew ``run_id``'s liveness key, its record and its index entries, in one round trip.

        ``key`` is the minted key the run acts as, whose per-key index holds it (``None`` for none).
        """
        pipe = r.pipeline()
        self._keep_alive(
            pipe,
            run_id,
            tool_name=tool_name,
            key=key,
            result_ttl_seconds=result_ttl_seconds,
            liveness_ttl_seconds=liveness_ttl_seconds,
        )
        await pipe.execute()

    async def mark_terminal_if_running(self, r: Any, run_id: str, fields: dict[str, str], ttl: int) -> bool:
        """Compare-and-set terminal write, applied only while the stored ``status`` is still ``running``.

        Writes ``fields`` (the new ``status`` + ``finished_at`` and any ``result``/
        ``error``) and refreshes the record TTL, but ONLY while the stored ``status`` is
        still ``running`` — enforcing the one-way ``lost`` invariant atomically (see
        ``_TERMINAL_CAS_LUA``). Returns ``True`` when this call performed the transition,
        ``False`` when the record was no longer ``running`` (another writer reached a
        terminal state first).
        """
        flat: list[Any] = []
        for field, value in fields.items():
            flat.extend((field, value))
        written = await r.eval(_TERMINAL_CAS_LUA, 1, self.run_key(run_id), ttl, *flat)
        return bool(written)

    # -- reads ---------------------------------------------------------------

    async def get_run(self, r: Any, run_id: str) -> dict[str, str] | None:
        """The run record for ``run_id`` as a field map, or ``None`` when absent."""
        record = await r.hgetall(self.run_key(run_id))
        return record or None

    async def get_runs(self, r: Any, run_ids: list[str]) -> list[dict[str, str] | None]:
        """Batch ``HGETALL`` for many run ids in ONE pipeline, aligned to the input order.

        A vanished record maps to ``None`` (no per-id N+1).
        """
        if not run_ids:
            return []
        pipe = r.pipeline()
        for run_id in run_ids:
            pipe.hgetall(self.run_key(run_id))
        return [record or None for record in await pipe.execute()]

    async def liveness_present(self, r: Any, run_id: str) -> bool:
        """Whether ``run_id``'s liveness key is currently present."""
        return await r.get(self.liveness_key(run_id)) is not None

    async def liveness_present_many(self, r: Any, run_ids: list[str]) -> list[bool]:
        """Batch liveness-key ``GET`` for many run ids in ONE pipeline, aligned to the input order.

        Each entry is ``True`` when that run's liveness key is present.
        """
        if not run_ids:
            return []
        pipe = r.pipeline()
        for run_id in run_ids:
            pipe.get(self.liveness_key(run_id))
        return [value is not None for value in await pipe.execute()]

    async def recent_run_ids(self, r: Any, tool_name: str, limit: int, key: str | None = None) -> list[str]:
        """The most-recent-first run ids for ``tool_name``, up to ``limit``.

        Highest score (most recent start) first. With ``key`` given, reads that key's per-key
        index; without it, the shared index.
        """
        return await r.zrevrange(self.recent_key(tool_name, key), 0, limit - 1)

    async def prune_recent(self, r: Any, tool_name: str, run_id: str, key: str | None = None) -> None:
        """Drop ``run_id`` from the recent-runs index the matching list reads.

        Prunes the SAME index the list read: the per-key index for a restricted key (``key``
        given), the shared index otherwise — so an expired entry is never pruned from the
        wrong index.
        """
        await r.zrem(self.recent_key(tool_name, key), run_id)
