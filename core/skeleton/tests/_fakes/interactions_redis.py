"""In-memory async fake of the redis surface the interactions store, the
``ask`` helper, and the interactions router exercise.

Covers hashes, strings (incr/decr/set with EX/PX/PXAT and NX), streams (xadd/xdel/xrange/
xrevrange/xread), sorted sets (zadd with ``GT``, zrem/zremrangebyscore/zcard/zrange/
zrangebyscore), sets (sadd/smembers), lists (lpush/rpush/lrange/ltrim) with a
blocking ``blpop``, key TTLs with ``EXPIRE`` ``NX``/``GT`` options and ``TTL``
(an injectable clock so expiry is driven explicitly, never by wall-clock), a
scripted ``eval`` emulating the store's atomic pending-deadline purge, and a
pipeline honoring the watch/multi transaction shape ``record_answer`` /
``prune_pending`` rely on. Values are strings, matching the pooled
``RedisClient``'s ``decode_responses=True`` default.
"""

from __future__ import annotations

import asyncio
import time

from redis.exceptions import WatchError


class _FakePipeline:
    """A pipeline with two modes: queued by default (everything runs on
    ``execute``), and immediate between ``watch`` and ``multi`` (reads run at
    once and return values), exactly as redis-py drives a WATCH/MULTI block.

    WATCH is enforced like real Redis: the versions of the watched keys are
    snapshotted at ``watch`` time and re-checked at ``execute``; a concurrent
    write to any watched key aborts the transaction with ``WatchError`` and runs
    none of the queued commands. This lets tests catch a store that watches the
    wrong key set."""

    def __init__(self, redis: FakeRedis) -> None:
        self._r = redis
        self._queue: list[tuple[str, tuple, dict]] = []
        self._watching = False
        self._in_multi = False
        self._watched: dict[str, int] = {}

    async def __aenter__(self) -> _FakePipeline:
        return self

    async def __aexit__(self, *exc) -> bool:
        await self.reset()
        return False

    def _immediate(self) -> bool:
        return self._watching and not self._in_multi

    async def watch(self, *keys) -> bool:
        self._watching = True
        self._watched.update({k: self._r._versions.get(k, 0) for k in keys})
        return True

    def multi(self) -> None:
        self._in_multi = True

    async def reset(self) -> None:
        self._queue.clear()
        self._watching = False
        self._in_multi = False
        self._watched.clear()

    def _dispatch(self, name: str, args: tuple, kwargs: dict):
        if self._immediate():

            async def _run():
                return getattr(self._r, "_" + name)(*args, **kwargs)

            return _run()
        self._queue.append((name, args, kwargs))
        return self

    def xadd(self, *a, **k):
        return self._dispatch("xadd", a, k)

    def xdel(self, *a, **k):
        return self._dispatch("xdel", a, k)

    def xrange(self, *a, **k):
        return self._dispatch("xrange", a, k)

    def hset(self, *a, **k):
        return self._dispatch("hset", a, k)

    def hget(self, *a, **k):
        return self._dispatch("hget", a, k)

    def hdel(self, *a, **k):
        return self._dispatch("hdel", a, k)

    def hgetall(self, *a, **k):
        return self._dispatch("hgetall", a, k)

    def hmget(self, *a, **k):
        return self._dispatch("hmget", a, k)

    def incr(self, *a, **k):
        return self._dispatch("incr", a, k)

    def decr(self, *a, **k):
        return self._dispatch("decr", a, k)

    def get(self, *a, **k):
        return self._dispatch("get", a, k)

    def exists(self, *a, **k):
        return self._dispatch("exists", a, k)

    def set(self, *a, **k):
        return self._dispatch("set", a, k)

    def sadd(self, *a, **k):
        return self._dispatch("sadd", a, k)

    def srem(self, *a, **k):
        return self._dispatch("srem", a, k)

    def zadd(self, *a, **k):
        return self._dispatch("zadd", a, k)

    def zrem(self, *a, **k):
        return self._dispatch("zrem", a, k)

    def zscore(self, *a, **k):
        return self._dispatch("zscore", a, k)

    def zremrangebyscore(self, *a, **k):
        return self._dispatch("zremrangebyscore", a, k)

    def rpush(self, *a, **k):
        return self._dispatch("rpush", a, k)

    def lpush(self, *a, **k):
        return self._dispatch("lpush", a, k)

    def ltrim(self, *a, **k):
        return self._dispatch("ltrim", a, k)

    def lrange(self, *a, **k):
        return self._dispatch("lrange", a, k)

    def expire(self, *a, **k):
        return self._dispatch("expire", a, k)

    def pexpire(self, *a, **k):
        return self._dispatch("pexpire", a, k)

    def pexpireat(self, *a, **k):
        return self._dispatch("pexpireat", a, k)

    def ttl(self, *a, **k):
        return self._dispatch("ttl", a, k)

    def pttl(self, *a, **k):
        return self._dispatch("pttl", a, k)

    def smembers(self, *a, **k):
        return self._dispatch("smembers", a, k)

    def delete(self, *a, **k):
        return self._dispatch("delete", a, k)

    def eval(self, *a, **k):
        return self._dispatch("eval", a, k)

    async def execute(self) -> list:
        # A watched key changed since ``watch`` → abort, running no queued command. A watched
        # key that expired since ``watch`` counts as changed, as in Redis 7.
        for key in self._watched:
            self._r._expired(key)
        for key, version in self._watched.items():
            if self._r._versions.get(key, 0) != version:
                await self.reset()
                raise WatchError()
        results = []
        for name, args, kwargs in self._queue:
            results.append(getattr(self._r, "_" + name)(*args, **kwargs))
        await self.reset()
        return results


class FakeRedis:
    def __init__(self) -> None:
        self._hashes: dict[str, dict[str, str]] = {}
        self._strings: dict[str, str] = {}
        self._streams: dict[str, list[tuple[str, dict]]] = {}
        self._zsets: dict[str, dict[str, float]] = {}
        self._lists: dict[str, list[str]] = {}
        self._sets: dict[str, set[str]] = {}
        # Absolute expiry (in ``self.time`` units) per key; expiry is lazily
        # enforced by every command, reads and writes alike, so a write to a
        # lapsed key starts a fresh key with no TTL, as in Redis. Tests advance
        # ``self.time`` to drive TTL.
        self._ttls: dict[str, float] = {}
        self.time = 0.0
        # Monotonic per-stream entry counter — survives MAXLEN trimming so ids
        # never repeat.
        self._stream_seq: dict[str, int] = {}
        # Monotonic per-key write version, bumped on every mutation; the pipeline's
        # WATCH snapshots and re-checks these to detect concurrent writes.
        self._versions: dict[str, int] = {}

    def advance(self, seconds: float) -> None:
        self.time += seconds

    def _bump(self, key: str) -> None:
        self._versions[key] = self._versions.get(key, 0) + 1

    def _expired(self, key: str) -> bool:
        exp = self._ttls.get(key)
        if exp is not None and self.time >= exp:
            self._drop(key)
            return True
        return False

    def _drop(self, key: str) -> None:
        for store in (self._hashes, self._strings, self._streams, self._zsets, self._lists, self._sets):
            store.pop(key, None)
        self._ttls.pop(key, None)
        self._bump(key)

    # -- internal command impls (shared by direct calls + pipeline) ----------

    def _xadd(self, key, fields, maxlen=None, approximate=False) -> str:
        self._expired(key)
        stream = self._streams.setdefault(key, [])
        # 1-based monotonic ids (independent of the current length, which shrinks
        # on trim) so the "0-0" tail sentinel (which assumes stream ids are
        # always greater than 0-0, as real Redis millisecond ids are) delivers
        # every entry rather than dropping the first.
        seq = self._stream_seq[key] = self._stream_seq.get(key, 0) + 1
        entry_id = f"{seq}-0"
        stream.append((entry_id, {str(k): str(v) for k, v in fields.items()}))
        # MAXLEN trims the oldest entries; the fake trims exactly (a valid
        # realization of approximate trimming, which only permits keeping MORE).
        if maxlen is not None and len(stream) > maxlen:
            del stream[: len(stream) - maxlen]
        self._bump(key)
        return entry_id

    def _xdel(self, key, *entry_ids) -> int:
        self._expired(key)
        stream = self._streams.get(key, [])
        kept = [entry for entry in stream if entry[0] not in entry_ids]
        removed = len(stream) - len(kept)
        if removed:
            self._streams[key] = kept
            self._bump(key)
        return removed

    def _xrange(self, key, count=None) -> list[tuple[str, dict]]:
        self._expired(key)
        entries = list(self._streams.get(key, []))
        return entries[:count] if count is not None else entries

    def _hset(self, key, field=None, value=None, mapping=None) -> int:
        # Mirror redis-py ``hset``: either a single field/value pair or a ``mapping``
        # (or both). The interactions store uses the ``mapping=`` form; the sub-MCP
        # store uses the field/value form.
        self._expired(key)
        h = self._hashes.setdefault(key, {})
        items = dict(mapping) if mapping else {}
        if field is not None:
            items[field] = value
        h.update({str(k): str(v) for k, v in items.items()})
        self._bump(key)
        return len(items)

    def _hget(self, key, field):
        self._expired(key)
        return self._hashes.get(key, {}).get(field)

    def _hincrby(self, key, field, amount) -> int:
        self._expired(key)
        h = self._hashes.setdefault(key, {})
        value = int(h.get(field, "0")) + int(amount)
        h[field] = str(value)
        self._bump(key)
        return value

    def _hdel(self, key, *fields) -> int:
        self._expired(key)
        h = self._hashes.get(key, {})
        removed = sum(1 for f in fields if h.pop(f, None) is not None)
        self._bump(key)
        return removed

    def _hgetall(self, key) -> dict:
        self._expired(key)
        return dict(self._hashes.get(key, {}))

    def _hmget(self, key, keys) -> list:
        self._expired(key)
        h = self._hashes.get(key, {})
        return [h.get(field) for field in keys]

    def _incr(self, key) -> int:
        self._expired(key)
        value = int(self._strings.get(key, "0")) + 1
        self._strings[key] = str(value)
        self._bump(key)
        return value

    def _decr(self, key) -> int:
        self._expired(key)
        value = int(self._strings.get(key, "0")) - 1
        self._strings[key] = str(value)
        self._bump(key)
        return value

    def _get(self, key):
        self._expired(key)
        return self._strings.get(key)

    def _set(self, key, value, ex=None, nx=False, px=None, pxat=None) -> bool | None:
        self._expired(key)
        if nx and key in self._strings:
            # Mirror ``SET ... NX``: an existing key is left as it stands and the reply is nil.
            return None
        self._strings[key] = str(value)
        # Mirror ``SET`` without KEEPTTL: a new value discards any prior TTL.
        if ex is not None:
            self._ttls[key] = self.time + ex
        elif px is not None:
            self._ttls[key] = self.time + px / 1000
        elif pxat is not None:
            self._ttls[key] = self._at(pxat)
        else:
            self._ttls.pop(key, None)
        self._bump(key)
        return True

    def _zadd(self, key, mapping, gt=False, nx=False, xx=False) -> int:
        self._expired(key)
        z = self._zsets.get(key, {}) if xx else self._zsets.setdefault(key, {})
        added = 0
        for member, score in mapping.items():
            member = str(member)
            score = float(score)
            if member not in z:
                # ``XX`` never adds a member.
                if not xx:
                    z[member] = score
                    added += 1
            elif not nx and (not gt or score > z[member]):
                # ``NX`` never updates an existing member; ``GT`` updates one only when the
                # new score is greater; with neither, every write updates unconditionally.
                z[member] = score
        self._bump(key)
        return added

    def _zscore(self, key, member) -> float | None:
        self._expired(key)
        return self._zsets.get(key, {}).get(str(member))

    def _zrem(self, key, *members) -> int:
        self._expired(key)
        z = self._zsets.get(key, {})
        removed = sum(1 for m in members if z.pop(str(m), None) is not None)
        self._bump(key)
        return removed

    def _zremrangebyscore(self, key, min_score, max_score) -> int:
        self._expired(key)
        z = self._zsets.get(key, {})
        doomed = [m for m, s in z.items() if min_score <= s <= max_score]
        for m in doomed:
            del z[m]
        self._bump(key)
        return len(doomed)

    def _zrangebyscore(self, key, min_score, max_score) -> list[str]:
        self._expired(key)
        z = self._zsets.get(key, {})
        matched = sorted(((m, s) for m, s in z.items() if min_score <= s <= max_score), key=lambda kv: kv[1])
        return [m for m, _ in matched]

    def _rpush(self, key, *values) -> int:
        self._expired(key)
        lst = self._lists.setdefault(key, [])
        lst.extend(str(v) for v in values)
        self._bump(key)
        return len(lst)

    def _lpush(self, key, *values) -> int:
        self._expired(key)
        lst = self._lists.setdefault(key, [])
        # redis LPUSH prepends each value in turn, so the last argument ends up at
        # the head — mirror that ordering exactly.
        for value in values:
            lst.insert(0, str(value))
        self._bump(key)
        return len(lst)

    def _lrange(self, key, start, stop) -> list[str]:
        self._expired(key)
        lst = self._lists.get(key, [])
        if stop == -1:
            return lst[start:]
        return lst[start : stop + 1]

    def _ltrim(self, key, start, stop) -> bool:
        self._expired(key)
        # Keep only the inclusive ``[start, stop]`` slice, mirroring redis LTRIM
        # (``stop == -1`` means through the tail); a key trimmed empty is dropped.
        lst = self._lists.get(key)
        if lst is None:
            return True
        trimmed = lst[start:] if stop == -1 else lst[start : stop + 1]
        if trimmed:
            self._lists[key] = trimmed
        else:
            self._lists.pop(key, None)
        self._bump(key)
        return True

    def _expire(self, key, ttl, nx=False, gt=False) -> bool:
        # Mirror redis: EXPIRE on a missing key is a no-op returning False.
        self._expired(key)
        if not any(
            key in store for store in (self._hashes, self._strings, self._streams, self._zsets, self._lists, self._sets)
        ):
            return False
        new_exp = self.time + ttl
        current = self._ttls.get(key)  # None == no expiry, treated as infinity
        if nx and current is not None:
            # NX sets a TTL only when the key currently has none.
            return False
        if gt and (current is None or new_exp <= current):
            # GT sets only when the new expiry is greater than the current one; a
            # key with no expiry counts as infinity, so GT never fires on it.
            return False
        self._ttls[key] = new_exp
        self._bump(key)
        return True

    def _delete(self, *keys) -> int:
        removed = 0
        for key in keys:
            self._expired(key)
            present = any(
                key in store
                for store in (self._hashes, self._strings, self._streams, self._zsets, self._lists, self._sets)
            )
            if present:
                self._drop(key)
                removed += 1
        return removed

    def _sadd(self, key, *members) -> int:
        self._expired(key)
        s = self._sets.setdefault(key, set())
        added = 0
        for member in members:
            if str(member) not in s:
                s.add(str(member))
                added += 1
        self._bump(key)
        return added

    def _srem(self, key, *members) -> int:
        self._expired(key)
        s = self._sets.get(key, set())
        removed = 0
        for member in members:
            if str(member) in s:
                s.discard(str(member))
                removed += 1
        self._bump(key)
        return removed

    def _smembers(self, key) -> set[str]:
        self._expired(key)
        return set(self._sets.get(key, set()))

    # -- direct (non-pipeline) async surface ---------------------------------

    async def xrange(self, key, count=None) -> list[tuple[str, dict]]:
        return self._xrange(key, count)

    async def xrevrange(self, key, count=None) -> list[tuple[str, dict]]:
        entries = list(reversed(self._streams.get(key, [])))
        return entries[:count] if count is not None else entries

    async def xread(self, streams: dict, block=None):
        result = []
        for key, cursor in streams.items():
            entries = [(eid, fields) for eid, fields in self._streams.get(key, []) if _entry_gt(eid, cursor)]
            if entries:
                result.append((key, entries))
        return result

    async def hgetall(self, key) -> dict:
        return self._hgetall(key)

    async def hget(self, key, field):
        return self._hget(key, field)

    async def hmget(self, key, keys) -> list:
        return self._hmget(key, keys)

    async def hset(self, key, field=None, value=None, mapping=None) -> int:
        return self._hset(key, field, value, mapping)

    async def hdel(self, key, *fields) -> int:
        return self._hdel(key, *fields)

    async def get(self, key):
        return self._get(key)

    async def set(self, key, value, ex=None, nx=False, px=None, pxat=None) -> bool | None:
        return self._set(key, value, ex=ex, nx=nx, px=px, pxat=pxat)

    async def zadd(self, key, mapping, gt=False, xx=False) -> int:
        return self._zadd(key, mapping, gt=gt, xx=xx)

    async def zrem(self, key, *members) -> int:
        return self._zrem(key, *members)

    async def zscore(self, key, member) -> float | None:
        return self._zscore(key, member)

    async def zremrangebyscore(self, key, min_score, max_score) -> int:
        return self._zremrangebyscore(key, min_score, max_score)

    async def zrangebyscore(self, key, min_score, max_score) -> list[str]:
        return self._zrangebyscore(key, min_score, max_score)

    async def eval(self, script, numkeys, *keys_and_args):
        return self._eval(script, numkeys, *keys_and_args)

    def _eval(self, script, numkeys, *keys_and_args):
        """Emulate the store's server-side Lua scripts, recognized by their marker
        comments. Signature-compatible with ``redis.eval(script, numkeys, *keys,
        *args)``. Synchronous so the pipeline dispatcher (which reaches ``_``-prefixed
        command impls) can queue ``pipe.eval`` alongside the other write commands, the
        way the add pipeline commits the media set-or-extend eval.

        * ``interactions:pending-deadline-purge`` — RE-READS the deadline index at
          eval time (the atomicity the deterministic revive test relies on) before
          each per-group index delete; it leaves the count key untouched.
        * ``interactions:open-slot-reserve`` — purges stale open members, then
          admits (ZADD) the member only while the live count is below the limit,
          all in one call (the atomicity the concurrency-cap test relies on).
        * ``interactions:continuation-retry-claim`` — score-guards a due
          continuation record, advances its exponential backoff (never past the record's
          ``deadline_ms`` before it, where the claim asks), and returns the
          record hash as a flat ``[k, v, ...]`` array (matching Lua ``HGETALL``);
          ``nil`` when not due or already re-claimed, and the ``'dropped'`` marker
          on an orphan member whose record TTL-expired (reconciled off the index).
        * ``interactions:media-set-or-extend`` — reads the group media index, SADDs
          the add's new ids, then set-or-extends (EXPIRE NX then GT) the index and every
          member ``media:{id}`` key to the group horizon, all in one call.
        * ``interactions:park-due-clear`` — reads the owed record's ``run_delivery_id``,
          deletes the record, drops the member from its due index and from that run's
          park index, all in one call."""
        keys = keys_and_args[:numkeys]
        args = keys_and_args[numkeys:]
        if "interactions:pending-deadline-purge" in script:
            pending_deadline_key, pending_key = keys[0], keys[1]
            now_ms, current = float(args[0]), str(args[1])
            expired = self._zrangebyscore(pending_deadline_key, 0, now_ms)
            purged = 0
            for group in expired:
                if group == current:
                    # The current add's group is skipped — it is becoming live.
                    continue
                self._zrem(pending_key, group)
                self._zrem(pending_deadline_key, group)
                purged += 1
            return purged
        if "interactions:open-slot-reserve" in script:
            open_key = keys[0]
            now_ms, limit, score, member = float(args[0]), int(args[1]), float(args[2]), str(args[3])
            self._zremrangebyscore(open_key, 0, now_ms)
            if len(self._zsets.get(open_key, {})) >= limit:
                return 0
            self._zadd(open_key, {member: score})
            return 1
        if "interactions:media-set-or-extend" in script:
            index_key = keys[0]
            ttl, prefix = float(args[0]), str(args[1])
            new_ids = [str(a) for a in args[2:]]
            members = set(self._smembers(index_key))
            for media_id in new_ids:
                if media_id not in members:
                    self._sadd(index_key, media_id)
                    members.add(media_id)
            if members:
                self._expire(index_key, ttl, nx=True)
                self._expire(index_key, ttl, gt=True)
                for media_id in members:
                    media_key = prefix + media_id
                    self._expire(media_key, ttl, nx=True)
                    self._expire(media_key, ttl, gt=True)
            return len(members)
        if "interactions:continuation-retry-claim" in script:
            index_key, record_key = keys[0], keys[1]
            member = str(args[0])
            now_ms, base_ms, cap_ms = float(args[1]), float(args[2]), float(args[3])
            score = self._zsets.get(index_key, {}).get(member)
            if score is None:
                return None
            if score > now_ms:
                return None
            self._expired(record_key)
            if not self._hashes.get(record_key):
                # Orphan index member (record hash TTL-expired past its retention
                # horizon) — reconcile it off and signal the terminal drop.
                self._zrem(index_key, member)
                return "dropped"
            attempts = self._hincrby(record_key, "attempts", 1)
            delay = base_ms * (2 ** (attempts - 1))
            if delay > cap_ms:
                delay = cap_ms
            next_at = now_ms + delay
            if len(args) > 4 and str(args[4]) == "deadline":
                deadline_ms = float(self._hashes[record_key]["deadline_ms"])
                if now_ms < deadline_ms < next_at:
                    next_at = deadline_ms
            self._zadd(index_key, {member: next_at})
            flat: list[str] = []
            for field, value in self._hashes.get(record_key, {}).items():
                flat.extend((field, value))
            return flat
        if "interactions:park-due-clear" in script:
            record_key, index_key = keys[0], keys[1]
            member, run_parks_prefix = str(args[0]), str(args[1])
            run_delivery_id = self._hget(record_key, "run_delivery_id")
            self._delete(record_key)
            self._zrem(index_key, member)
            if run_delivery_id is not None:
                self._srem(run_parks_prefix + run_delivery_id, member)
            return 1
        raise NotImplementedError("FakeRedis.eval only emulates the interactions Lua scripts")

    async def sadd(self, key, *members) -> int:
        return self._sadd(key, *members)

    async def srem(self, key, *members) -> int:
        return self._srem(key, *members)

    async def smembers(self, key) -> set[str]:
        return self._smembers(key)

    async def delete(self, *keys) -> int:
        return self._delete(*keys)

    async def expire(self, key, ttl, nx=False, gt=False) -> bool:
        return self._expire(key, ttl, nx=nx, gt=gt)

    async def pexpire(self, key, ttl_ms, nx=False, gt=False) -> bool:
        return self._pexpire(key, ttl_ms, nx=nx, gt=gt)

    def _pexpire(self, key, ttl_ms, nx=False, gt=False) -> bool:
        return self._expire(key, ttl_ms / 1000, nx=nx, gt=gt)

    async def pexpireat(self, key, when_ms) -> bool:
        return self._pexpireat(key, when_ms)

    def _pexpireat(self, key, when_ms) -> bool:
        return self._expire(key, self._at(when_ms) - self.time)

    def _at(self, when_ms: int) -> float:
        # An absolute wall-clock instant in epoch ms, placed on the injectable clock as the
        # same distance from now, so ``advance`` drives it like any relative TTL.
        return self.time + (when_ms / 1000 - time.time())

    async def exists(self, *keys) -> int:
        return self._exists(*keys)

    def _exists(self, *keys) -> int:
        count = 0
        for key in keys:
            self._expired(key)
            if any(
                key in store
                for store in (self._hashes, self._strings, self._streams, self._zsets, self._lists, self._sets)
            ):
                count += 1
        return count

    async def ttl(self, key) -> int:
        return self._ttl(key)

    def _ttl(self, key) -> int:
        # Mirror redis TTL: -2 for a missing key, -1 for a key with no expiry, else the
        # milliseconds remaining rounded to the nearest second, so a key with under half a
        # second left reads 0 while it still exists.
        remaining = self._pttl(key)
        if remaining < 0:
            return remaining
        return (remaining + 500) // 1000

    async def pttl(self, key) -> int:
        return self._pttl(key)

    def _pttl(self, key) -> int:
        # Mirror redis PTTL: -2 for a missing key, -1 for a key with no expiry, else the
        # whole milliseconds remaining.
        self._expired(key)
        present = any(
            key in store for store in (self._hashes, self._strings, self._streams, self._zsets, self._lists, self._sets)
        )
        if not present:
            return -2
        exp = self._ttls.get(key)
        if exp is None:
            return -1
        return max(0, round((exp - self.time) * 1000))

    async def zcard(self, key) -> int:
        return len(self._zsets.get(key, {}))

    async def zrange(self, key, start, stop, withscores=False) -> list:
        members = sorted(self._zsets.get(key, {}).items(), key=lambda kv: (kv[1], kv[0]))
        window = members[start:] if stop == -1 else members[start : stop + 1]
        return [(m, float(score)) for m, score in window] if withscores else [m for m, _ in window]

    async def blpop(self, keys, timeout=0):
        # The timeout is satisfied by EITHER clock: real elapsed time (tests
        # that await concurrent work) or the injectable ``self.time`` (tests
        # that drive expiry with ``advance()``), so both styles can time out
        # a blocked waiter.
        wall_start = asyncio.get_event_loop().time()
        fake_start = self.time
        while True:
            for key in keys:
                lst = self._lists.get(key)
                if lst:
                    return key, lst.pop(0)
            wall_elapsed = asyncio.get_event_loop().time() - wall_start
            if wall_elapsed >= timeout or (self.time - fake_start) >= timeout:
                return None
            await asyncio.sleep(0.005)

    async def lpush(self, key, *values) -> int:
        self._expired(key)
        return self._lpush(key, *values)

    async def lrange(self, key, start, stop) -> list[str]:
        self._expired(key)
        return self._lrange(key, start, stop)

    async def ltrim(self, key, start, stop) -> bool:
        self._expired(key)
        return self._ltrim(key, start, stop)

    def pipeline(self) -> _FakePipeline:
        return _FakePipeline(self)


def _entry_gt(entry_id: str, cursor: str) -> bool:
    """Stream id ordering for ``xread``: entries strictly after ``cursor``."""

    def parse(eid: str) -> tuple[int, int]:
        a, _, b = eid.partition("-")
        return int(a), int(b or 0)

    return parse(entry_id) > parse(cursor)
