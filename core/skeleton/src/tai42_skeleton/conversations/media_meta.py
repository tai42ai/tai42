"""The inbound-media metadata store on the conversations Redis (keyspace: ``media-meta``).

One hash per ingested media keyed by ``media_id`` carries the served blob's metadata plus its
ownership state; a sibling durable sorted-set index scores every ``media_id`` at its retention
horizon in EPOCH SECONDS. The hash holds NO Redis TTL — the durable index is the enumerator the
reaper walks, so a horizon never expires the hash out from under the reaper and orphans its blob.

A media is pending, or owned by the record ``bound_record_id`` names. A pending media holds one
``claim:<kind>:<record id>`` field per record claiming it, valued by its claim's order. Every
mutation is a SINGLE Lua script, so its checks, the hash write and the expiry-index write are
ATOMIC: never a hash without its member (a permanent orphan), never a member without its hash (a
premature reap). A media the reaper is removing is ``retiring``: no script claims, settles or binds it.
A media whose owning record is being written without it, or deleted, is ``let_go``, scored at a horizon:
once due, that record is asked whether it still names the media.

A media holds one ``outcome:<to-format>`` field per format it was converted to: the conversion's result, a media
of its own that the converted file owns as a record of the kind :data:`CONVERSION_MEDIA_KIND`, or its failure.
"""

from __future__ import annotations

from collections.abc import Awaitable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Final, cast

from pydantic import BaseModel, Field
from tai42_contract.interactions.models import MediaKind
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.utils.redis_typing import awaited, eval_script

_NO_BACKEND = "inbound media metadata requires the redis conversations backend"

# The blob key prefix for every ingested media. The path is a pure function of the ``media_id``, so the
# ingest seam that writes the blob and the reaper that deletes it derive the SAME path from the id alone.
INBOUND_MEDIA_BLOB_PREFIX = "inbound-media/"

CONVERSION_MEDIA_KIND: Final = "conversion"
"""The record kind a converted file is to its results: the record's id is the file's media id."""

_CLAIM_PREFIX = "claim:"
_OUTCOME_PREFIX = "outcome:"


def inbound_media_blob_path(media_id: str) -> str:
    """The blob key for ``media_id`` — the one path both the ingest seam and the reaper address."""
    return f"{INBOUND_MEDIA_BLOB_PREFIX}{media_id}"


def _claim_field(kind: str, record_id: str) -> str:
    return f"{_CLAIM_PREFIX}{kind}:{record_id}"


def _claims_of(hashed: dict[str, str]) -> tuple[MediaClaim, ...]:
    ordered = sorted((int(order), field) for field, order in hashed.items() if field.startswith(_CLAIM_PREFIX))
    claims = []
    for _, field in ordered:
        kind, _, record_id = field.removeprefix(_CLAIM_PREFIX).partition(":")
        claims.append(MediaClaim(kind=kind, record_id=record_id))
    return tuple(claims)


def _outcomes_of(hashed: dict[str, str]) -> dict[str, ConversionOutcome]:
    return {
        field.removeprefix(_OUTCOME_PREFIX): ConversionOutcome.model_validate_json(value)
        for field, value in hashed.items()
        if field.startswith(_OUTCOME_PREFIX)
    }


def _result_ids(outcomes: dict[str, ConversionOutcome]) -> tuple[str, ...]:
    return tuple(outcome.media_id for outcome in outcomes.values() if outcome.media_id is not None)


# The claim fields of the hash ``key``.
_CLAIM_FIELDS_LUA = (
    f"local CLAIM_PREFIX = '{_CLAIM_PREFIX}'\n"
    + """
local function claim_fields(key)
  local fields = {}
  for _, field in ipairs(redis.call('HKEYS', key)) do
    if string.sub(field, 1, #CLAIM_PREFIX) == CLAIM_PREFIX then table.insert(fields, field) end
  end
  return fields
end
"""
)

# Atomic write of the metadata hash AND its expiry-index member. The expiry score is validated
# numeric at the TOP, before any write, so a malformed score aborts the whole script leaving
# NEITHER the hash nor the member. ARGV = mime, size, sha256, filename, kind, storage_path,
# pending, owner_channel_id, owner_participant_identity, bound_record_id, expiry_at, media_id, owner_principal.
_MEDIA_PUT_LUA = """
-- conversations:media-meta:put
local score = tonumber(ARGV[11])
if score == nil then return redis.error_reply('media-meta put: expiry score is not a number') end
redis.call('HSET', KEYS[1],
  'mime', ARGV[1], 'size', ARGV[2], 'sha256', ARGV[3], 'filename', ARGV[4], 'kind', ARGV[5],
  'storage_path', ARGV[6], 'pending', ARGV[7], 'owner_channel_id', ARGV[8],
  'owner_participant_identity', ARGV[9], 'bound_record_id', ARGV[10], 'owner_principal', ARGV[13],
  'bound_record_kind', '', 'retiring', '0')
redis.call('ZADD', KEYS[2], score, ARGV[12])
return 1
"""

# Atomic claim of a principal's pending media for one record. Codes: -1 unknown, retiring, expired (an
# owned one too, once due: its record released it) or not the principal's (one uniform code); -3 claimed
# by other records and not yet resolved (the caller asks their readers, then runs it again resolved);
# 0 already claimed by this record (nothing added); 1 claimed, the horizon moved to ARGV[4]; 2 owned by a
# record and not due (the writing record holds its id).
# ARGV = claim field, principal, now, horizon, media_id, resolved ('1' or '0').
_MEDIA_CLAIM_LUA = (
    _CLAIM_FIELDS_LUA
    + """
-- conversations:media-meta:claim
local now = tonumber(ARGV[3])
if now == nil then return redis.error_reply('media-meta claim: now is not a number') end
local horizon = tonumber(ARGV[4])
if horizon == nil then return redis.error_reply('media-meta claim: horizon is not a number') end
if redis.call('EXISTS', KEYS[1]) == 0 then return -1 end
if redis.call('HGET', KEYS[1], 'retiring') == '1' then return -1 end
local exp = redis.call('ZSCORE', KEYS[2], ARGV[5])
if redis.call('HGET', KEYS[1], 'pending') == '0' then
  if exp and tonumber(exp) <= now then return -1 end
  return 2
end
if redis.call('HEXISTS', KEYS[1], ARGV[1]) == 1 then return 0 end
if ARGV[6] == '0' and #claim_fields(KEYS[1]) > 0 then return -3 end
if redis.call('HGET', KEYS[1], 'owner_principal') ~= ARGV[2] then return -1 end
if (not exp) or tonumber(exp) < now then return -1 end
redis.call('HSET', KEYS[1], ARGV[1], redis.call('HINCRBY', KEYS[1], 'claim_seq', 1))
redis.call('ZADD', KEYS[2], horizon, ARGV[5])
return 1
"""
)

# Atomic settle of a pending media to one written record, its claims cleared. Codes: -1 removed or
# retiring (nothing changes); 0 already owned (the record holds its id); 1 now owned by this record.
# ARGV = record kind, record id, horizon ('' for none: the record's own life), media_id.
_MEDIA_SETTLE_LUA = (
    _CLAIM_FIELDS_LUA
    + """
-- conversations:media-meta:settle
if redis.call('EXISTS', KEYS[1]) == 0 then return -1 end
if redis.call('HGET', KEYS[1], 'retiring') == '1' then return -1 end
if redis.call('HGET', KEYS[1], 'pending') == '0' then return 0 end
local horizon = nil
if ARGV[3] ~= '' then
  horizon = tonumber(ARGV[3])
  if horizon == nil then return redis.error_reply('media-meta settle: horizon is not a number') end
end
for _, field in ipairs(claim_fields(KEYS[1])) do redis.call('HDEL', KEYS[1], field) end
redis.call('HSET', KEYS[1], 'pending', '0', 'bound_record_kind', ARGV[1], 'bound_record_id', ARGV[2])
if horizon == nil then
  redis.call('ZREM', KEYS[2], ARGV[4])
else
  redis.call('ZADD', KEYS[2], horizon, ARGV[4])
end
return 1
"""
)

# Atomic drop of one record's claim on a pending media; its horizon stays. ARGV = claim field.
_MEDIA_DROP_LUA = """
-- conversations:media-meta:drop
if redis.call('HGET', KEYS[1], 'pending') ~= '1' then return 0 end
return redis.call('HDEL', KEYS[1], ARGV[1])
"""

# Atomic mark of a pending media for removal where its horizon is still the score the reaper read.
# Codes: 1 marked retiring, or its hash already gone; 0 kept (owned meanwhile, or its horizon moved).
# ARGV = media_id, the score read.
_MEDIA_RETIRE_LUA = """
-- conversations:media-meta:retire
local read = tonumber(ARGV[2])
if read == nil then return redis.error_reply('media-meta retire: read score is not a number') end
if redis.call('EXISTS', KEYS[1]) == 0 then return 1 end
if redis.call('HGET', KEYS[1], 'pending') ~= '1' then return 0 end
local exp = redis.call('ZSCORE', KEYS[2], ARGV[1])
if (not exp) or tonumber(exp) ~= read then return 0 end
redis.call('HSET', KEYS[1], 'retiring', '1')
return 1
"""

# Atomic mark of the media a record owns as let go, its horizon ARGV[3]; another record's, a pending or a
# removed one is left. ARGV = record kind, record id, horizon, media_id.
_MEDIA_LET_GO_LUA = """
-- conversations:media-meta:let-go
local horizon = tonumber(ARGV[3])
if horizon == nil then return redis.error_reply('media-meta let-go: horizon is not a number') end
if redis.call('HGET', KEYS[1], 'pending') ~= '0' then return 0 end
if redis.call('HGET', KEYS[1], 'bound_record_kind') ~= ARGV[1]
   or redis.call('HGET', KEYS[1], 'bound_record_id') ~= ARGV[2] then
  return 0
end
redis.call('HSET', KEYS[1], 'let_go', '1')
redis.call('ZADD', KEYS[2], horizon, ARGV[4])
return 1
"""

# Atomic return of a let-go media to its record's own life, its horizon still the score read: a write
# that marked it again meanwhile keeps its mark. ARGV = media_id, the score read.
_MEDIA_KEEP_LUA = """
-- conversations:media-meta:keep
local read = tonumber(ARGV[2])
if read == nil then return redis.error_reply('media-meta keep: read score is not a number') end
local exp = redis.call('ZSCORE', KEYS[2], ARGV[1])
if (not exp) or tonumber(exp) ~= read then return 0 end
redis.call('HDEL', KEYS[1], 'let_go')
redis.call('ZREM', KEYS[2], ARGV[1])
return 1
"""

# Atomic write of a file's conversion outcome for one to-format. Codes: -1 the file is removed or retiring;
# 0 a result stands for the to-format (nothing changes); 1 written, a failure that stood replaced.
# ARGV = outcome field, the outcome's JSON.
_MEDIA_OUTCOME_LUA = """
-- conversations:media-meta:outcome
if redis.call('EXISTS', KEYS[1]) == 0 then return -1 end
if redis.call('HGET', KEYS[1], 'retiring') == '1' then return -1 end
local standing = redis.call('HGET', KEYS[1], ARGV[1])
if standing and cjson.decode(standing).media_id then return 0 end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
return 1
"""

# Atomic bind of a media to the record its owner names. Codes: -1 unknown / retiring / expired / not-owned (one
# uniform code, no ownership oracle); -3 pending and claimed by records, not yet resolved (the caller asks
# their readers, then runs it again resolved); 0 already bound to the SAME record (re-scored, idempotent);
# 1 a pending media just bound; 2 owned by another record, whatever its pending owner or horizon (the
# record named holds its id, nothing written). The owner is a channel's visitor (the pair, principal '') or a
# principal (the pair ''), matched whole. ARGV = record_id, channel_id, participant_identity, now,
# expiry_at, media_id, resolved ('1' or '0'), principal.
_MEDIA_BIND_LUA = (
    _CLAIM_FIELDS_LUA
    + """
-- conversations:media-meta:bind
local now = tonumber(ARGV[4])
if now == nil then return redis.error_reply('media-meta bind: now is not a number') end
local score = tonumber(ARGV[5])
if score == nil then return redis.error_reply('media-meta bind: expiry score is not a number') end
if redis.call('EXISTS', KEYS[1]) == 0 then return -1 end
if redis.call('HGET', KEYS[1], 'retiring') == '1' then return -1 end
local exp = redis.call('ZSCORE', KEYS[2], ARGV[6])
local lapsed = (not exp) or tonumber(exp) < now
if redis.call('HGET', KEYS[1], 'pending') == '0' then
  if redis.call('HGET', KEYS[1], 'bound_record_kind') == ''
     and redis.call('HGET', KEYS[1], 'bound_record_id') == ARGV[1] then
    if lapsed then return -1 end
    redis.call('ZADD', KEYS[2], score, ARGV[6])
    return 0
  end
  return 2
end
if ARGV[7] == '0' and #claim_fields(KEYS[1]) > 0 then return -3 end
if lapsed then return -1 end
if redis.call('HGET', KEYS[1], 'owner_channel_id') ~= ARGV[2]
   or redis.call('HGET', KEYS[1], 'owner_participant_identity') ~= ARGV[3]
   or redis.call('HGET', KEYS[1], 'owner_principal') ~= ARGV[8] then
  return -1
end
redis.call('HSET', KEYS[1], 'pending', '0', 'bound_record_id', ARGV[1])
redis.call('ZADD', KEYS[2], score, ARGV[6])
return 1
"""
)


@dataclass(frozen=True, slots=True)
class MediaClaim:
    """One record's claim on a pending media: the record's kind and its id."""

    kind: str
    record_id: str


class ConversionOutcome(BaseModel):
    """What a file's last conversion to one format gave: ``media_id`` its result, or ``error`` why it failed.

    ``tool`` is the default that counted, ``None`` where the pair had no conversion.
    """

    tool: str | None = None
    at: datetime
    media_id: str | None = None
    error: str | None = None


class OutcomeWrite(Enum):
    """What the write of a conversion's outcome found: the file gone, a result standing, or neither, so written."""

    FILE_GONE = -1
    RESULT_STANDS = 0
    WRITTEN = 1


class InboundMediaMeta(BaseModel):
    """One ingested media's stored metadata plus its ownership state — a skeleton-internal shape.

    ``pending`` is ``True`` until a record owns it: the record it was bound to (``bound_record_kind``
    ``None``), or the record of a settled claim (``bound_record_kind`` its kind); ``bound_record_id`` is that
    record's id, ``None`` while pending. ``claims`` are the records claiming a pending media, first claim
    first. The pending owner is a channel's visitor (``owner_channel_id``, ``owner_participant_identity``),
    or a principal (``owner_principal``, the two channel fields empty). ``let_go`` marks an owned media its
    record's write or delete lets go. ``converted`` holds the file's conversion outcomes by to-format. NOT a
    contract model.
    """

    media_id: str
    mime: str
    size: int
    sha256: str
    filename: str
    kind: MediaKind
    storage_path: str
    pending: bool
    owner_channel_id: str
    owner_participant_identity: str
    owner_principal: str | None = None
    bound_record_kind: str | None = None
    bound_record_id: str | None = None
    claims: tuple[MediaClaim, ...] = ()
    retiring: bool = False
    let_go: bool = False
    converted: dict[str, ConversionOutcome] = Field(default_factory=dict)

    @property
    def result_ids(self) -> tuple[str, ...]:
        """The media ids of the results the file's conversion outcomes name."""
        return _result_ids(self.converted)


class InboundMediaMetaStore:
    """The metadata hash + durable expiry-index store on the conversations Redis."""

    __slots__ = ("settings",)

    def __init__(self, settings: ConversationsSettings) -> None:
        """Bind the conversations ``settings``, refusing with a loud 501 without the redis conversations backend.

        The store shares the conversations Redis and prefix.
        """
        if settings.in_memory:
            raise NotSupportedError(_NO_BACKEND)
        self.settings = settings

    def meta_key(self, media_id: str) -> str:
        """The metadata hash key for ``media_id`` (a 43-char urlsafe id — no ``:`` — sits LAST)."""
        return f"{self.settings.prefix}:media-meta:{media_id}"

    @property
    def expiry_key(self) -> str:
        """The durable sorted-set expiry index — member = ``media_id``, score = horizon in epoch seconds."""
        return f"{self.settings.prefix}:media-meta:expiry"

    async def put(
        self,
        media_id: str,
        *,
        mime: str,
        size: int,
        sha256: str,
        filename: str,
        kind: MediaKind,
        storage_path: str,
        pending: bool,
        owner_channel_id: str,
        owner_participant_identity: str,
        bound_record_id: str | None,
        expiry_at: float,
        owner_principal: str | None = None,
    ) -> None:
        """Write the metadata hash AND the expiry-index member in ONE atomic script."""
        async with client_ctx(RedisClient, self.settings.redis) as r:
            await eval_script(
                r,
                _MEDIA_PUT_LUA,
                2,
                self.meta_key(media_id),
                self.expiry_key,
                mime,
                str(size),
                sha256,
                filename,
                kind.value,
                storage_path,
                "1" if pending else "0",
                owner_channel_id,
                owner_participant_identity,
                bound_record_id or "",
                str(expiry_at),
                media_id,
                owner_principal or "",
            )

    async def _run(self, script: str, media_id: str, *args: str) -> int:
        async with client_ctx(RedisClient, self.settings.redis) as r:
            return int(await eval_script(r, script, 2, self.meta_key(media_id), self.expiry_key, *args))

    async def claim(
        self, media_id: str, *, kind: str, record_id: str, principal: str, now: float, horizon: float, resolved: bool
    ) -> int:
        """Claim ``principal``'s pending media for the record, moving its horizon to ``horizon``; the script's code."""
        return await self._run(
            _MEDIA_CLAIM_LUA,
            media_id,
            _claim_field(kind, record_id),
            principal,
            str(now),
            str(horizon),
            media_id,
            "1" if resolved else "0",
        )

    async def settle(self, media_id: str, *, kind: str, record_id: str, horizon: float | None) -> int:
        """Make the record owner of the pending media, its horizon ``horizon`` (``None``: none); the script's code."""
        return await self._run(
            _MEDIA_SETTLE_LUA, media_id, kind, record_id, "" if horizon is None else str(horizon), media_id
        )

    async def drop(self, media_id: str, *, kind: str, record_id: str) -> None:
        """Remove the record's claim on the pending media; its horizon stays."""
        await self._run(_MEDIA_DROP_LUA, media_id, _claim_field(kind, record_id))

    async def retire(self, media_id: str, *, read_score: float) -> bool:
        """Mark the pending media retiring where its horizon is still ``read_score``; whether the reaper removes it."""
        return await self._run(_MEDIA_RETIRE_LUA, media_id, media_id, str(read_score)) == 1

    async def let_go(self, media_id: str, *, kind: str, record_id: str, horizon: float) -> None:
        """Mark the media the record owns let go, due at ``horizon``; a media it does not own is left."""
        await self._run(_MEDIA_LET_GO_LUA, media_id, kind, record_id, str(horizon), media_id)

    async def keep(self, media_id: str, *, read_score: float) -> None:
        """Clear the media's let-go mark and its horizon where that is still ``read_score``."""
        await self._run(_MEDIA_KEEP_LUA, media_id, media_id, str(read_score))

    async def write_outcome(self, media_id: str, *, to_format: str, outcome: ConversionOutcome) -> OutcomeWrite:
        """Write the file's conversion ``outcome`` for ``to_format`` while the file stands and no result does."""
        code = await self._run(
            _MEDIA_OUTCOME_LUA,
            media_id,
            f"{_OUTCOME_PREFIX}{to_format}",
            outcome.model_dump_json(exclude_none=True),
        )
        return OutcomeWrite(code)

    async def make_due(self, media_id: str, *, now: float) -> None:
        """Score ``media_id`` due at ``now``, so the retention reaper — its one deleter — removes it next."""
        async with client_ctx(RedisClient, self.settings.redis) as r:
            await awaited(r.zadd(self.expiry_key, {media_id: now}))

    async def bind(
        self,
        media_id: str,
        *,
        record_id: str,
        channel_id: str,
        participant_identity: str,
        now: float,
        expiry_at: float,
        resolved: bool,
        principal: str | None = None,
    ) -> int:
        """Run the atomic bind check + flip; return the code the wrapper maps to a typed result.

        The owner is the channel pair, or ``principal`` with the two channel fields empty.
        """
        return await self._run(
            _MEDIA_BIND_LUA,
            media_id,
            record_id,
            channel_id,
            participant_identity,
            str(now),
            str(expiry_at),
            media_id,
            "1" if resolved else "0",
            principal or "",
        )

    async def get(self, media_id: str) -> InboundMediaMeta | None:
        """The stored metadata for ``media_id``, or ``None`` when absent."""
        async with client_ctx(RedisClient, self.settings.redis) as r:
            hashed = await cast("Awaitable[dict[str, str]]", awaited(r.hgetall(self.meta_key(media_id))))
        if not hashed:
            return None
        return InboundMediaMeta(
            media_id=media_id,
            mime=hashed["mime"],
            size=int(hashed["size"]),
            sha256=hashed["sha256"],
            filename=hashed["filename"],
            kind=MediaKind(hashed["kind"]),
            storage_path=hashed["storage_path"],
            pending=hashed["pending"] == "1",
            owner_channel_id=hashed["owner_channel_id"],
            owner_participant_identity=hashed["owner_participant_identity"],
            owner_principal=hashed["owner_principal"] or None,
            bound_record_kind=hashed["bound_record_kind"] or None,
            bound_record_id=hashed["bound_record_id"] or None,
            claims=_claims_of(hashed),
            retiring=hashed["retiring"] == "1",
            let_go=hashed.get("let_go") == "1",
            converted=_outcomes_of(hashed),
        )

    async def pending_states(self, media_ids: Sequence[str]) -> dict[str, bool]:
        """Each stored id among ``media_ids`` to whether it is pending, read in one round trip."""
        async with client_ctx(RedisClient, self.settings.redis) as r:
            pipe = r.pipeline()
            for media_id in media_ids:
                pipe.hget(self.meta_key(media_id), "pending")
            found = await pipe.execute()
        return {media_id: flag == "1" for media_id, flag in zip(media_ids, found, strict=True) if flag is not None}

    async def score(self, media_id: str) -> float | None:
        """The expiry-index score (the remaining-horizon source for the served route), or ``None``."""
        async with client_ctx(RedisClient, self.settings.redis) as r:
            return await awaited(r.zscore(self.expiry_key, media_id))

    async def delete(self, media_id: str) -> tuple[str, ...]:
        """Delete the metadata hash AND its expiry member atomically (the reaper deletes the blob first).

        Returns the media ids of the results the deleted record named, an outcome written up to the delete included.
        """
        async with client_ctx(RedisClient, self.settings.redis) as r:
            pipe = r.pipeline(transaction=True)
            pipe.hgetall(self.meta_key(media_id))
            pipe.delete(self.meta_key(media_id))
            pipe.zrem(self.expiry_key, media_id)
            hashed, _, _ = await pipe.execute()
        return _result_ids(_outcomes_of(hashed))

    async def due_expiry_ids(self, now: float, *, limit: int = 500) -> list[str]:
        """Up to ``limit`` ``media_id``s whose expiry horizon is at or before ``now`` (the reaper's work list)."""
        async with client_ctx(RedisClient, self.settings.redis) as r:
            return await awaited(r.zrangebyscore(self.expiry_key, 0, now, start=0, num=limit))


async def file_names_result(file_id: str, media_id: str) -> bool:
    """Whether a conversion outcome of the file ``file_id`` names ``media_id`` as its result; a gone file names none."""
    from tai42_skeleton.conversations.cache import get_conversations_manager

    meta = await get_conversations_manager().media_meta.get(file_id)
    return meta is not None and media_id in meta.result_ids
