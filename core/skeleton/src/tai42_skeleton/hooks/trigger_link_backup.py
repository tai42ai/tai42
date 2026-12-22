"""Trigger-link backup: export the live records (with their full token hashes) and the tombstones, restore them.

The export carries hashes, never a raw token. Restore and tombstone import are each ONE Lua
script, so no live record survives unindexed, none is revived behind a tombstone, and an
imported tombstone kills a live pair with it. Every malformed input is a loud
:class:`~tai42_skeleton.hooks.trigger_links.TriggerLinkError`.
"""

from __future__ import annotations

import json
import logging
import math
import re
from datetime import UTC, datetime

from pydantic import ValidationError
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.authz.execution import IdentityAuthorityError, RunsAsScan, RunsAsWriteError
from tai42_skeleton.authz.token_free import TokenFreeConditionError
from tai42_skeleton.hooks.cache import get_hooks_manager
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings
from tai42_skeleton.hooks.trigger_links import (
    LOG_HASH_PREFIX,
    TRIGGER_LINK_KIND,
    TriggerLinkError,
    TriggerLinkRecord,
    as_str,
    redis_hooks_manager,
    scan_all_keys,
    trigger_link_json,
    validate_link_name,
)
from tai42_skeleton.utils.redis_typing import awaited, eval_script

logger = logging.getLogger(__name__)

# A stored token hash is a lowercase sha256 hexdigest.
_HEX64 = re.compile(r"^[0-9a-f]{64}\Z")

# One atomic restore. KEYS[1]=name key. ARGV = rec_prefix, tomb_prefix, token_hash,
# record_json, ttl (0 = permanent, >0 = seconds). A tombstoned hash is refused
# in-script (a revoke racing the restore must not slip a live pair in behind a fresh
# tombstone); the incoming hash already live under a DIFFERENT name is refused (one
# name per hash); a name pointing at a DIFFERENT hash is displacement — its record
# is DEL'd (no tombstone: displacement is not revocation). Returns one of
# skipped_tombstoned / hash_conflict / updated / created.
_RESTORE_LUA = """
-- trigger:restore:atomic
local name_key = KEYS[1]
local rec_prefix, tomb_prefix, token_hash, record_json, ttl =
  ARGV[1], ARGV[2], ARGV[3], ARGV[4], tonumber(ARGV[5])
if redis.call('EXISTS', tomb_prefix .. token_hash) == 1 then
  return 'skipped_tombstoned'
end
local rec_key = rec_prefix .. token_hash
local current = redis.call('GET', name_key)
local function write_pair()
  if ttl > 0 then
    redis.call('SET', name_key, token_hash, 'EX', ttl)
    redis.call('SET', rec_key, record_json, 'EX', ttl)
  else
    redis.call('SET', name_key, token_hash)
    redis.call('SET', rec_key, record_json)
  end
end
if current == token_hash then
  write_pair()
  return 'updated'
end
if redis.call('EXISTS', rec_key) == 1 then
  return 'hash_conflict'
end
if current then
  redis.call('DEL', rec_prefix .. current)
  write_pair()
  return 'updated'
end
write_pair()
return 'created'
"""

# One atomic tombstone import. KEYS[1]=tomb key. ARGV = rec_prefix, name_prefix,
# token_hash. Writes the tombstone AND, atomically, kills any record still live under
# that hash plus the name key indexing it (only while that name key still points at this
# hash). Returns 1 when a live pair was killed, 0 otherwise.
_TOMBSTONE_LUA = """
-- trigger:tombstone:atomic
local tomb_key = KEYS[1]
local rec_prefix, name_prefix, token_hash = ARGV[1], ARGV[2], ARGV[3]
redis.call('SET', tomb_key, '1')
local rec_key = rec_prefix .. token_hash
local record = redis.call('GET', rec_key)
if not record then
  return 0
end
redis.call('DEL', rec_key)
local name = cjson.decode(record)['name']
if name then
  local name_key = name_prefix .. name
  if redis.call('GET', name_key) == token_hash then
    redis.call('DEL', name_key)
  end
end
return 1
"""


async def export_trigger_links() -> dict:
    """The trigger-link records (each with its FULL token hash) plus the tombstone hashes.

    For the ``webhooks`` backup section. The full hash rides here by construction
    (hash-not-token); the list route keeps returning only the prefix. On an in-memory
    deployment the store provably holds none, so this returns truthfully empty rather than
    refusing (hooks export is unaffected).
    """
    manager = get_hooks_manager()
    if isinstance(manager, InMemoryHooksManager):
        return {"trigger_links": [], "tombstones": []}

    settings: HooksSettings = manager.settings
    name_prefix = settings.trigger_name_key_prefix
    tomb_prefix = settings.trigger_tomb_key_prefix

    links: list[dict] = []
    async with client_ctx(RedisClient, settings.redis) as r:
        name_keys = await scan_all_keys(r, settings.trigger_name_scan_pattern())
        if name_keys:
            hashes = await awaited(r.mget(name_keys))
            pairs = [(nk, h) for nk, h in zip(name_keys, hashes, strict=True) if h is not None]
            if pairs:
                record_keys = [settings.trigger_record_key(as_str(h)) for _nk, h in pairs]
                records = await awaited(r.mget(record_keys))
                for (name_key, token_hash), record_raw in zip(pairs, records, strict=True):
                    if record_raw is None:
                        name = as_str(name_key).removeprefix(name_prefix)
                        logger.warning("hooks: trigger link name %r has no record; excluded from export", name)
                        continue
                    links.append(
                        {
                            "name": as_str(name_key).removeprefix(name_prefix),
                            "token_hash": as_str(token_hash),
                            "record": json.loads(as_str(record_raw)),
                        }
                    )
        tomb_keys = await scan_all_keys(r, settings.trigger_tomb_scan_pattern())
        tombstones = [as_str(tk).removeprefix(tomb_prefix) for tk in tomb_keys]
    return {"trigger_links": links, "tombstones": tombstones}


async def bound_hashes_by_name() -> dict[str, str]:
    """Every ``name:*`` index binding on the store — ``name`` -> token hash, INCLUDING orphans.

    An orphan is a name key whose ``rec:*`` record is gone. This is the "what hash is
    bound under ANY name" view the import duplicate-hash refusal needs: revoke reads a
    name key's hash and DELs that record whether or not the record still exists, so an
    orphaned binding is authoritative. If import ignored orphans, a NEW name binding an
    already-orphaned hash would slip past the refusal, and later revoking the orphan would
    destroy the new name's live record. A name key nil between SCAN and MGET (a pure TTL
    race) is skipped. An in-memory deployment holds none, so this returns truthfully
    empty.
    """
    manager = get_hooks_manager()
    if isinstance(manager, InMemoryHooksManager):
        return {}

    settings: HooksSettings = manager.settings
    prefix = settings.trigger_name_key_prefix

    bindings: dict[str, str] = {}
    async with client_ctx(RedisClient, settings.redis) as r:
        name_keys = await scan_all_keys(r, settings.trigger_name_scan_pattern())
        if not name_keys:
            return bindings
        hashes = await awaited(r.mget(name_keys))
        for name_key, token_hash in zip(name_keys, hashes, strict=True):
            if token_hash is None:
                continue
            bindings[as_str(name_key).removeprefix(prefix)] = as_str(token_hash)
    return bindings


async def restore_trigger_link(*, name: str, token_hash: str, record: dict, scan: RunsAsScan) -> str:
    """Restore one exported record atomically.

    Refuses malformed triples loudly (name mismatch, pattern-violating name, non-hex
    hash, an ``expires_at`` that is unparseable or naive, a body failing model validation,
    a ``runs_as`` the write rule refuses, a key that is unusable, whose live fingerprint no
    longer matches, or whose policy a tokenless fire cannot evaluate); refuses a tombstoned hash
    (``skipped_tombstoned``) and a hash already live under a different name; skips an
    already-expired record (``skipped_expired``). Returns one of created / updated /
    skipped_tombstoned / skipped_expired.

    The write rule, key usability under the bound fingerprint and token-free evaluability are
    asserted here; that the key is the owner's is not (a transferred link keeps its former
    owner's key, which its fire's bind refuses), nor the pass-role half — this route is
    admin-only fenced. ``scan`` batches those reads so one key is read once across the whole
    restore.
    """
    manager = redis_hooks_manager()
    settings: HooksSettings = manager.settings

    if not isinstance(name, str):
        raise TriggerLinkError(400, "trigger link name must be a string")
    if not isinstance(token_hash, str):
        raise TriggerLinkError(400, "token_hash must be a string")
    validate_link_name(name)
    if not _HEX64.match(token_hash):
        raise TriggerLinkError(400, "token_hash must be a 64-character lowercase sha256 hexdigest")
    try:
        model = TriggerLinkRecord.model_validate(record)
    except ValidationError as exc:
        raise TriggerLinkError(400, f"invalid trigger link record: {refusals_text(TriggerLinkRecord, exc)}") from exc
    if model.name != name:
        raise TriggerLinkError(400, f"record name {model.name!r} does not match its index name {name!r}")

    ttl = _remaining_ttl(model.expires_at)
    if ttl is _EXPIRED:
        return "skipped_expired"
    # Type-narrowing invariant; the ``_EXPIRED`` case returned above (assert keeps the complexity floor).
    assert isinstance(ttl, int)  # noqa: S101

    # Settle the tombstone BEFORE reading the key, so an unusable key on an already-revoked
    # record stays a benign ``skipped_tombstoned`` instead of an import error. The check
    # inside ``_RESTORE_LUA`` stays authoritative; tombstones are never removed, so this
    # earlier read can only miss one, never invent one.
    async with client_ctx(RedisClient, settings.redis) as r:
        if await awaited(r.exists(settings.trigger_tomb_key(token_hash))):
            return "skipped_tombstoned"

    # Asserted before the write; a record that revives nothing never has its key read.
    try:
        await scan.assert_usable(TRIGGER_LINK_KIND.noun.one, model.runs_as, bound_fingerprint=model.runs_as_fingerprint)
    except (RunsAsWriteError, IdentityAuthorityError, TokenFreeConditionError) as exc:
        raise TriggerLinkError(400, str(exc)) from exc

    async with client_ctx(RedisClient, settings.redis) as r:
        result = await eval_script(
            r,
            _RESTORE_LUA,
            1,
            settings.trigger_name_key(name),
            settings.trigger_record_key_prefix,
            settings.trigger_tomb_key_prefix,
            token_hash,
            # Store the VALIDATED body, so a field coerced under validation cannot be
            # re-coerced differently at a read.
            trigger_link_json(model),
            str(ttl),
        )
    outcome = as_str(result)
    if outcome == "hash_conflict":
        raise TriggerLinkError(400, f"token hash for {name!r} is already live under a different name")
    return outcome


async def restore_tombstone(token_hash: str) -> None:
    """Restore a tombstone marker (idempotent).

    Refuses loudly in-memory and on a non-hex hash — an imported tombstone is a permanent
    kill switch, never written for garbage.

    The kill is ATOMIC with the marker: a link still live locally under that hash is
    deleted with it, record and name index together — otherwise the pair keeps showing
    up in listings and later backups while its door already answers the uniform 404.
    """
    manager = redis_hooks_manager()
    settings: HooksSettings = manager.settings
    if not isinstance(token_hash, str):
        raise TriggerLinkError(400, "token_hash must be a string")
    if not _HEX64.match(token_hash):
        raise TriggerLinkError(400, "token_hash must be a 64-character lowercase sha256 hexdigest")
    async with client_ctx(RedisClient, settings.redis) as r:
        killed = await eval_script(
            r,
            _TOMBSTONE_LUA,
            1,
            settings.trigger_tomb_key(token_hash),
            settings.trigger_record_key_prefix,
            settings.trigger_name_key_prefix,
            token_hash,
        )
    if killed:
        logger.info("hooks: imported tombstone killed a live trigger link hash=%s", token_hash[:LOG_HASH_PREFIX])


# -- internals ----------------------------------------------------------------


class _Expired:
    """A distinct sentinel for a computed ``ttl`` of "already expired".

    Kept distinct so it never collides with a real positive ttl.
    """


_EXPIRED = _Expired()


def _remaining_ttl(expires_at: str | None) -> int | _Expired:
    """The Lua ``ttl`` arg for a restore: 0 permanent, ``_EXPIRED`` when nothing remains, else seconds left.

    The remaining seconds are CEILed so a sub-second remainder restores with EX 1 (never
    EX 0, a Redis error).

    An ``expires_at`` that is unparseable, or parseable but NAIVE, is a loud typed
    refusal: the subtraction below would otherwise raise a bare ``TypeError`` that escapes
    the caller's per-record ``TriggerLinkError`` handler and tears the section mid-write.
    """
    if expires_at is None:
        return 0
    try:
        deadline = datetime.fromisoformat(expires_at)
    except ValueError as exc:
        raise TriggerLinkError(400, f"record expires_at {expires_at!r} is not a parseable timestamp") from exc
    if deadline.tzinfo is None or deadline.tzinfo.utcoffset(deadline) is None:
        raise TriggerLinkError(400, f"record expires_at {expires_at!r} carries no timezone offset")
    remaining = (deadline - datetime.now(UTC)).total_seconds()
    if remaining <= 0:
        return _EXPIRED
    return max(1, math.ceil(remaining))
