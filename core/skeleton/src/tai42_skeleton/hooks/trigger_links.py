"""Trigger links — minted, token-bearing PUBLIC capability URLs that fire a hook topic.

A trigger link resolves a raw token to a hook TOPIC (plus optional per-link
``tool_kwargs``, which fill only the arguments each fired hook's author left unpinned)
and lets whoever holds the URL dispatch the topic's registered hooks — the
QR-on-a-wall backend. A link's DISPATCH runs as its ``runs_as`` key (the deployment's own
identity with access control off) — a fire is refused once that key is deleted, disabled,
emptied of policy, or its owner is — while each fired hook runs as its OWN ``runs_as``. A link also records
whether the door demands an authenticated caller (``require_api_key``).
Three STRING keys per link, all built ONLY by
the :class:`HooksSettings` key helpers (the literal key strings live nowhere else):

- a RECORD key (keyed by ``sha256(token)``) — the record JSON; the resolver's
  lookup key. The RAW token is never stored — a link's QR is unrecoverable by design.
- a NAME-index key (keyed by the link name) — its value is the token hash; the
  revocation/list index the operator holds once the token is gone (revoke is by NAME).
- a TOMBSTONE key (keyed by ``sha256(token)``) — the permanent revocation marker.

Both the record and name keys are written in ONE Lua script (a ``MULTI`` cannot
branch on the name key's existence, so it could strand the loser's record key on a
name collision); revoke is ONE Lua script too, so no record ever dies without its
tombstone. Every miss at
the door answers the SAME uniform 404 (unknown / expired / revoked / tombstoned /
verifier-bound / in-memory are deliberately indistinguishable to the caller); the
server log distinguishes what it can by hash prefix. Every error RAISES (fail
closed) — a store or verifier-lookup failure is a 500, never a soft dispatch.

Trigger links REQUIRE the Redis hooks backend: an in-memory hooks deployment would
make a supposedly durable public URL per-worker, restart-volatile state — a
correctness lie — so the CRUD refuses loudly with a 501 and the resolver answers
the uniform 404.
"""

from __future__ import annotations

import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, Final

from pydantic import ConfigDict, Field, ValidationError, field_validator, model_validator
from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipAct, OwnershipLevel
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.clients.redis_text import redis_text
from tai42_kit.utils.data.string_util import hash_api_key

from tai42_skeleton.authz.execution import (
    bind_execution_identity,
)
from tai42_skeleton.hooks.cache import get_hooks_manager
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings
from tai42_skeleton.hooks.trigger_auth import TriggerAuth, link_trigger_auth
from tai42_skeleton.ownership import check_act
from tai42_skeleton.utils.finite_json import (
    NonFiniteNumberError,
    UnstorableJsonError,
    readable_model_json,
    refuse_non_finite_floats,
)
from tai42_skeleton.utils.redis_typing import awaited, eval_script

logger = logging.getLogger(__name__)

# The single uniform door miss — unknown / expired / revoked / tombstoned /
# verifier-bound / in-memory all answer this, so the public surface leaks no oracle
# distinguishing them (the server log records the real cause by hash prefix).
_UNKNOWN_OR_EXPIRED = "unknown or expired trigger link"

# The loud in-memory refusal for the CRUD seams (the resolver stays the uniform 404).
_IN_MEMORY_REFUSAL = "trigger links require the redis hooks backend"

# The name is the revocation handle AND rides a URL path segment AND a CLI argument:
# it must address cleanly through the DELETE route, a proxy's dot-segment
# normalization, and a shell option parser. So the first character is never ``-``
# (a leading-dash name parses as a CLI option) and the name carries at least one
# ``[A-Za-z0-9_]`` word character (a pure-dot/pure-dash name normalizes or parses
# away). Max 64 chars. Never sanitized/mutated — a violation is rejected loudly.
_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.][A-Za-z0-9_.-]{0,63}\Z")
_NAME_WORD_CHAR = re.compile(r"[A-Za-z0-9_]")
_NAME_RULE = (
    "a trigger link name must match ^[A-Za-z0-9_.-]{1,64}$, start with a non-'-' character, "
    "and carry at least one letter, digit, or underscore"
)


# The upper PHYSICAL expiry bound (not a product ceiling — there is none): a conservative
# cap comfortably inside both the ``expires_at`` datetime arithmetic and Redis's EX range,
# so a larger ttl is surfaced as a loud 400 rather than a raw store error deeper down.
_MAX_TTL_SECONDS = 10**10

# The number of hex chars of the token hash a log line names — enough to correlate a
# creation/list/resolve/revoke in the log stream, far too few to be the credential.
LOG_HASH_PREFIX = 12

# The Lua function that writes a link's name key and its record key, both expiring after ``ttl``
# seconds where it is above 0.
WRITE_PAIR_LUA = """
local function write_pair(name_key, rec_key, token_hash, record_json, ttl)
  if ttl > 0 then
    redis.call('SET', name_key, token_hash, 'EX', ttl)
    redis.call('SET', rec_key, record_json, 'EX', ttl)
  else
    redis.call('SET', name_key, token_hash)
    redis.call('SET', rec_key, record_json)
  end
end
""".strip()

# One atomic pair-write. KEYS[1]=name key. ARGV = rec_prefix, token_hash, record_json,
# ttl (0 = permanent, >0 = seconds). The name key present ⇒ write NOTHING ⇒ signal
# taken; absent ⇒ write both (both EX ttl when timed), so a timed link's pair expires
# together and Redis erases it with no cleanup job.
_CREATE_LUA = f"""
-- trigger:create:atomic
{WRITE_PAIR_LUA}
local name_key = KEYS[1]
local rec_prefix, token_hash, record_json, ttl = ARGV[1], ARGV[2], ARGV[3], tonumber(ARGV[4])
if redis.call('EXISTS', name_key) == 1 then
  return 0
end
write_pair(name_key, rec_prefix .. token_hash, token_hash, record_json, ttl)
return 1
"""

# One atomic revoke. KEYS[1]=name key. ARGV = rec_prefix, tomb_prefix. Reads the
# name key's CURRENT hash IN-SCRIPT, DELs that record key + the name key, and writes
# the permanent tombstone — so a revoke racing a same-name re-create cannot orphan
# the new record key. Returns the hash on success, false on a missing name.
_REVOKE_LUA = """
-- trigger:revoke:atomic
local name_key = KEYS[1]
local rec_prefix, tomb_prefix = ARGV[1], ARGV[2]
local token_hash = redis.call('GET', name_key)
if not token_hash then
  return false
end
redis.call('DEL', rec_prefix .. token_hash)
redis.call('DEL', name_key)
redis.call('SET', tomb_prefix .. token_hash, '1')
return token_hash
"""


class TriggerLinkError(Exception):
    """A typed trigger-link failure carrying the HTTP status the adapters map it to.

    ``status`` is 400 (an invalid ttl/name/params or verifier-bound topic), 404
    (the uniform door/revoke miss), 409 (a taken explicit name), or 501 (the
    in-memory-mode refusal). The message is the operator-facing text.
    """

    def __init__(self, status: int, message: str) -> None:
        """Carry the HTTP ``status`` the adapters map this failure to and the operator-facing ``message``."""
        super().__init__(message)
        self.status = status
        self.message = message


#: The trigger link's owned kind: a team thing.
TRIGGER_LINK_KIND: Final = OwnedKind(
    level=OwnershipLevel.TEAM,
    key="trigger-links",
    feature="hooks",
    noun=KindNoun(one="trigger link", many="trigger links"),
)


class TriggerLinkRecord(OwnedRecord):
    """The stored record body of one trigger link, validated at every read and on restore.

    Validated so a malformed backup never revives a live URL that 500s at every fire.
    ``runs_as`` is the key the dispatch runs as and ``runs_as_fingerprint`` its per-mint
    anchor, present where the key is; the restore's write rule decides a record carrying none.
    """

    model_config = ConfigDict(extra="forbid")

    ownership_kind: ClassVar[OwnedKind] = TRIGGER_LINK_KIND

    name: str
    topic: str
    runs_as: str | None = Field(default=None, min_length=1)
    runs_as_fingerprint: str | None = Field(default=None, min_length=1)
    # Required: absence is corruption, not a token-only link (no writer omits it).
    require_api_key: bool
    tool_kwargs: dict[str, Any] | None = None
    created_at: str
    expires_at: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _names_its_key(cls, data: Any) -> Any:
        if isinstance(data, dict) and not {"runs_as", "runs_as_fingerprint"} <= data.keys():
            raise ValueError("a trigger link record names runs_as and runs_as_fingerprint, null where it has none")
        return data

    @field_validator("topic")
    @classmethod
    def _topic_non_empty(cls, value: str) -> str:
        if not value:
            raise ValueError("topic must be a non-empty string")
        return value

    @field_validator("tool_kwargs")
    @classmethod
    def _tool_kwargs_finite(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        refuse_non_finite_floats(value, "tool_kwargs")
        return value

    @field_validator("created_at")
    @classmethod
    def _created_at_parseable(cls, value: str) -> str:
        datetime.fromisoformat(value)
        return value


@dataclass(frozen=True)
class ListedTriggerLink:
    """One live link as the listing reads it: its record, its token hash's prefix and its derived ``trigger_auth``."""

    record: TriggerLinkRecord
    token_hash_prefix: str
    trigger_auth: TriggerAuth


def redis_hooks_manager() -> Any:
    """The Redis hooks manager, or a loud 501 when the deployment is in-memory."""
    manager = get_hooks_manager()
    if isinstance(manager, InMemoryHooksManager):
        raise TriggerLinkError(501, _IN_MEMORY_REFUSAL)
    return manager


def validate_link_name(name: str) -> None:
    """Refuse a link name the name rule does not admit, a loud 400; a name is never rewritten."""
    if not (_NAME_PATTERN.match(name) and _NAME_WORD_CHAR.search(name)):
        raise TriggerLinkError(400, _NAME_RULE)


def _validate_ttl(ttl_seconds: int | None) -> int:
    """The Lua ``ttl`` arg: 0 for a permanent link, else the positive seconds.

    A non-positive or over-physical-bound ttl is a loud 400, never a silent clamp.
    """
    if ttl_seconds is None:
        return 0
    if ttl_seconds <= 0:
        raise TriggerLinkError(
            400, f"ttl_seconds ({ttl_seconds}) must be a positive integer or null for a permanent link"
        )
    if ttl_seconds > _MAX_TTL_SECONDS:
        raise TriggerLinkError(
            400, f"ttl_seconds ({ttl_seconds}) exceeds the store's enforced expiry bound {_MAX_TTL_SECONDS}"
        )
    return ttl_seconds


async def _verifier_bound(manager: Any, topic: str) -> bool:
    """Whether ``topic`` carries a webhook-verifier binding.

    A lookup ERROR propagates (a 500) — never treated as unbound, which would
    create/fire on a verified topic.
    """
    return await manager.get_topic_verifier(topic) is not None


async def create_trigger_link(
    *,
    topic: str,
    name: str | None,
    ttl_seconds: int | None,
    tool_kwargs: dict[str, Any] | None,
    runs_as: str | None,
    runs_as_fingerprint: str | None,
    require_api_key: bool,
    ownership: dict[str, Any],
) -> dict:
    """Mint a trigger link for ``topic`` and return its carrier.

    ``ttl_seconds`` is the creator's explicit choice (``null`` permanent, positive timed);
    a verifier-bound topic is refused; ``tool_kwargs`` is stored verbatim and merges at
    each fire BELOW every fired hook's own static ``tool_kwargs``; ``runs_as`` is the key
    every dispatch runs as (the write rule, the caller's authority to delegate it, and the
    server-side derivation of ``runs_as_fingerprint`` are settled at the operation door
    before this write);
    ``require_api_key`` is the door's own authentication requirement; ``ownership`` is the
    record's ownership fields, settled at the operation door. Returns
    ``{"name", "trigger_path", "token", "topic", "expires_at"}`` — the ONLY place the raw
    token ever appears.

    An empty ``topic`` is refused HERE, the one point every minting edge passes through,
    so a minted record can never be one the restore path would reject.
    """
    manager = redis_hooks_manager()
    settings: HooksSettings = manager.settings

    if not topic:
        raise TriggerLinkError(400, "topic must be a non-empty string")

    ttl = _validate_ttl(ttl_seconds)

    if await _verifier_bound(manager, topic):
        raise TriggerLinkError(
            400, "topic has a webhook verifier binding; trigger links are refused for verified topics"
        )

    if tool_kwargs is not None and not isinstance(tool_kwargs, dict):
        raise TriggerLinkError(400, "tool_kwargs must be a JSON object or null")
    try:
        refuse_non_finite_floats(tool_kwargs, "tool_kwargs")
    except NonFiniteNumberError as exc:
        raise TriggerLinkError(400, str(exc)) from exc

    explicit_name = name is not None
    if explicit_name:
        if name is None:
            raise AssertionError
        validate_link_name(name)

    now = datetime.now(UTC)
    expires_at = (now + timedelta(seconds=ttl)).isoformat() if ttl > 0 else None

    async with client_ctx(RedisClient, settings.redis) as r:
        for _attempt in range(2):
            link_name = name if explicit_name else _default_name()
            token = f"trg-{secrets.token_urlsafe(32)}"
            token_hash = hash_api_key(token)
            record = TriggerLinkRecord(
                **ownership,
                name=link_name,
                topic=topic,
                runs_as=runs_as,
                runs_as_fingerprint=runs_as_fingerprint,
                require_api_key=require_api_key,
                tool_kwargs=tool_kwargs,
                created_at=now.isoformat(),
                expires_at=expires_at,
            )
            created = await eval_script(
                r,
                _CREATE_LUA,
                1,
                settings.trigger_name_key(link_name),
                settings.trigger_record_key_prefix,
                token_hash,
                trigger_link_json(record),
                str(ttl),
            )
            if created:
                logger.info(
                    "hooks: trigger link created by %s name=%s topic=%s ttl=%s",
                    ownership["owner"],
                    link_name,
                    topic,
                    ttl if ttl > 0 else "permanent",
                )
                return {
                    "name": link_name,
                    "trigger_path": f"/trigger/{token}",
                    "token": token,
                    "topic": topic,
                    "expires_at": expires_at,
                }
            # Name taken: an EXPLICIT name is the caller's unactionable conflict;
            # a GENERATED name retries ONCE with fresh entropy, then raises.
            if explicit_name:
                raise TriggerLinkError(409, "trigger link name already exists")
    raise TriggerLinkError(409, "generated trigger link name collided twice on mint; refusing to retry further")


def trigger_link_json(record: TriggerLinkRecord) -> str:
    """``record`` as its stored JSON; one the store cannot hold and read back is a loud 400."""
    try:
        return readable_model_json(record, f"the trigger link {record.name!r}")
    except UnstorableJsonError as exc:
        raise TriggerLinkError(400, str(exc)) from exc


def _default_name() -> str:
    return f"trg-link-{secrets.token_hex(4)}"


async def list_trigger_links() -> list[ListedTriggerLink]:
    """Every live trigger link by name: its record, its hash PREFIX and its DERIVED ``trigger_auth``.

    The hash prefix never exposes a raw token (none is stored). ``trigger_auth`` — how the
    door authenticates its caller — is derived from the record AND the topic verifier
    bindings as they stand NOW, so a topic that gained a verifier after the mint reads
    ``out-of-service``, not open. A name key whose record is absent is a PERMANENT orphan
    (a corrupt backup) and a record that fails validation is corrupt — each logged at WARNING
    and skipped, so one bad record cannot hide the healthy links the operator needs in order
    to revoke it; a name key whose value is nil (expired between SCAN and MGET) is a pure TTL
    race, skipped silently.
    """
    manager = redis_hooks_manager()
    settings: HooksSettings = manager.settings
    prefix = settings.trigger_name_key_prefix
    verifiers = await manager.all_topic_verifiers()

    listed: list[ListedTriggerLink] = []
    async with client_ctx(RedisClient, settings.redis) as r:
        name_keys = sorted(await scan_all_keys(r, settings.trigger_name_scan_pattern()))
        if not name_keys:
            return []
        hashes = await awaited(r.mget(name_keys))
        pairs = [(nk, h) for nk, h in zip(name_keys, hashes, strict=True) if h is not None]
        if not pairs:
            return []
        record_keys = [settings.trigger_record_key(redis_text(h)) for _nk, h in pairs]
        records = await awaited(r.mget(record_keys))
        for (name_key, token_hash), record_raw in zip(pairs, records, strict=True):
            name = redis_text(name_key).removeprefix(prefix)
            if record_raw is None:
                logger.warning("hooks: trigger link name %r has no record (permanent orphan); skipping", name)
                continue
            try:
                record = TriggerLinkRecord.model_validate_json(redis_text(record_raw))
            except ValidationError as exc:
                logger.warning("hooks: trigger link name %r has a corrupt record (%s); skipping", name, exc)
                continue
            listed.append(
                ListedTriggerLink(
                    record=record,
                    token_hash_prefix=redis_text(token_hash)[:LOG_HASH_PREFIX],
                    trigger_auth=link_trigger_auth(
                        require_api_key=record.require_api_key,
                        verifier_bound=record.topic in verifiers,
                    ),
                )
            )
    return listed


async def held_trigger_links() -> list[TriggerLinkRecord]:
    """Every live link's record, as :func:`list_trigger_links` reads them; none on an in-memory deployment."""
    if isinstance(get_hooks_manager(), InMemoryHooksManager):
        return []
    return [row.record for row in await list_trigger_links()]


async def get_trigger_link(name: str) -> TriggerLinkRecord | None:
    """The live link named ``name``'s record, ``None`` when no live link has that name.

    A name whose record is gone (expired between the two reads, or orphaned) is no live link.
    A stored record that fails validation raises.
    """
    manager = redis_hooks_manager()
    settings: HooksSettings = manager.settings
    async with client_ctx(RedisClient, settings.redis) as r:
        token_hash = await awaited(r.get(settings.trigger_name_key(name)))
        if token_hash is None:
            return None
        record_raw = await awaited(r.get(settings.trigger_record_key(redis_text(token_hash))))
    if record_raw is None:
        return None
    return TriggerLinkRecord.model_validate_json(redis_text(record_raw))


async def rewrite_trigger_link(record: TriggerLinkRecord) -> None:
    """Replace the live link ``record`` names with ``record``, its expiry kept.

    Raises the uniform 404 when no live link has that name — a link revoked or expired while
    the rewrite was being made is not revived.
    """
    manager = redis_hooks_manager()
    settings: HooksSettings = manager.settings
    async with client_ctx(RedisClient, settings.redis) as r:
        token_hash = await awaited(r.get(settings.trigger_name_key(record.name)))
        written = None
        if token_hash is not None:
            written = await awaited(
                r.set(
                    settings.trigger_record_key(redis_text(token_hash)),
                    trigger_link_json(record),
                    xx=True,
                    keepttl=True,
                )
            )
    if not written:
        raise TriggerLinkError(404, "unknown trigger link")


async def revoke_trigger_link(name: str) -> None:
    """Revoke a link by name.

    DELs the record + name keys and writes the permanent tombstone in ONE atomic script
    (so a revoke racing a same-name re-create cannot orphan a live record key). A missing
    name is a loud 404.
    """
    manager = redis_hooks_manager()
    settings: HooksSettings = manager.settings
    async with client_ctx(RedisClient, settings.redis) as r:
        token_hash = await eval_script(
            r,
            _REVOKE_LUA,
            1,
            settings.trigger_name_key(name),
            settings.trigger_record_key_prefix,
            settings.trigger_tomb_key_prefix,
        )
    if not token_hash:
        raise TriggerLinkError(404, "unknown trigger link")
    logger.info("hooks: trigger link revoked name=%s hash=%s", name, redis_text(token_hash)[:LOG_HASH_PREFIX])


async def resolve_trigger_token(token: str) -> TriggerLinkRecord:
    """Resolve a raw token to its link's record for a fire — multi-use, NO burn.

    ONE ``MGET`` of record + tombstone: a record miss OR a tombstone present ⇒ the uniform
    404 (a tombstoned hash is dead at the door itself, not only at backup import). A
    corrupt stored record — one failing :class:`TriggerLinkRecord` validation — raises (a
    500, nothing dispatched). The verifier binding is re-checked: a topic verified after the
    link was minted answers the SAME 404 + a server log naming the cause.
    ``require_api_key`` rides back for the door to decide — only it holds the request.
    """
    manager = get_hooks_manager()
    if isinstance(manager, InMemoryHooksManager):
        # Trigger links cannot exist in-memory; the CRUD refuses them, so a resolve
        # here is a miss like any other — logged with the token hash prefix and the
        # true cause, matching every other resolve outcome.
        logger.info(
            "hooks: trigger resolve miss hash=%s cause=in-memory-backend",
            hash_api_key(token)[:LOG_HASH_PREFIX],
        )
        raise TriggerLinkError(404, _UNKNOWN_OR_EXPIRED)

    settings: HooksSettings = manager.settings
    token_hash = hash_api_key(token)
    hash_prefix = token_hash[:LOG_HASH_PREFIX]
    async with client_ctx(RedisClient, settings.redis) as r:
        record_raw, tomb_raw = await awaited(
            r.mget([settings.trigger_record_key(token_hash), settings.trigger_tomb_key(token_hash)])
        )
    if tomb_raw is not None:
        logger.info("hooks: trigger resolve miss hash=%s cause=tombstoned", hash_prefix)
        raise TriggerLinkError(404, _UNKNOWN_OR_EXPIRED)
    if record_raw is None:
        logger.info("hooks: trigger resolve miss hash=%s cause=unknown-or-expired", hash_prefix)
        raise TriggerLinkError(404, _UNKNOWN_OR_EXPIRED)

    record = TriggerLinkRecord.model_validate_json(redis_text(record_raw))
    if await _verifier_bound(manager, record.topic):
        logger.info("hooks: trigger resolve miss hash=%s cause=verifier-bound", hash_prefix)
        raise TriggerLinkError(404, _UNKNOWN_OR_EXPIRED)

    logger.info("hooks: trigger resolve hit hash=%s outcome=accepted", hash_prefix)
    return record


async def assert_link_dispatchable(record: TriggerLinkRecord, *, door: str) -> None:
    """Assert the link ``record`` may dispatch through ``door`` now: its key binds, its owner's, and it is enabled.

    The dispatch is a use of the link, asked of the one check as the identity the dispatch
    binds. Raises :class:`~tai42_skeleton.authz.refusals.IdentityBindError` for a key that does
    not bind, :class:`~tai42_contract.ownership.RecordDisabledError` for a disabled link.
    """
    async with bind_execution_identity(
        record.runs_as, bound_fingerprint=record.runs_as_fingerprint, door=door, owner=record.owner
    ):
        await check_act(record, OwnershipAct.USE, name=record.name)


# -- Store reads shared with the backup seams --------------------------------


async def scan_all_keys(r: Any, pattern: str) -> list[str]:
    """Every key matching ``pattern`` once, across ALL SCAN pages.

    A first-page-only cursor bug would silently drop live links from the management
    surface and from backups; SCAN may also return a key more than once under a
    concurrent rehash, so duplicates are collapsed while first-seen order is preserved.
    """
    keys: list[str] = []
    cursor = 0
    while True:
        cursor, batch = await awaited(r.scan(cursor, match=pattern, count=100))
        keys.extend(redis_text(k) for k in batch)
        if cursor == 0:
            break
    return list(dict.fromkeys(keys))
