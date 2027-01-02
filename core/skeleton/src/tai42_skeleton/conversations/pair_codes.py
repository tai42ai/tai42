"""The single-use pair-code store: mint a code in one conversation, redeem it in another.

Redeeming folds the two conversations into one person on the same target.

Same single-use posture as the one-time claim-link store: a code is ``sha256``-at-rest, minted
with ``SET ... EX NX`` (retry once on the astronomically rare collision, then raise) and redeemed
in one Lua step so exactly one caller can ever win. The RAW code is never a key nor a value of this
store. The text that carries it to its recipient is kept in the conversation for that delivery and
read there by nothing else; a message ``notify_user`` sends stands whole in the notifications feed.

Rotation (one active code per minting conversation): an open-pointer key
(``conversations:open_code:<opaque-hash>``) holds the sha256 of the currently open code. A fresh
mint, in ONE Lua step, deletes the code the pointer names, writes the new sha-keyed record with a
TTL, and repoints the pointer — so minting again ROTATES: the previous code stops working the
moment a new one is issued. Re-mint is never idempotent: this store holds no raw code to return again.

Redeem reads the sha-keyed record and deletes it in the same step, unless the sender is the
conversation the code was minted in: that code stays open and raises
:class:`PairCodeOwnConversationError`. It deliberately does NOT touch the open pointer: only mint
reads the pointer, a stale pointer merely makes the next mint delete an already-gone code key (a
no-op), and it dies by TTL or the next mint's overwrite. Every miss — unknown, expired, or already
redeemed — raises the UNIFORM :class:`PairCodeInvalidError`, so the surface leaks no oracle.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta

from tai42_contract.conversations import (
    PAIR_CODE_ALPHABET,
    PAIR_CODE_BODY_LENGTH,
    PAIR_CODE_PREFIX,
    ConversationDoor,
    ConversationTargetKind,
    PairCodeInvalidError,
    PairCodeOwnConversationError,
)
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.clients.redis_text import redis_text
from tai42_kit.utils.data.string_util import hash_api_key

from tai42_skeleton.conversations.persons import _door_address_key
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.utils.redis_typing import eval_script

_NO_BACKEND = "conversation pair codes require the redis conversations backend"

_INVALID_CODE = "unknown, expired, or already redeemed pair code"

# One atomic mint-with-rotation. KEYS[1]=open-code pointer, KEYS[2]=new code record key.
# ARGV = new_code_hash, record_json, ttl_seconds, pair_code_key_prefix. A pre-existing new
# record key (an entropy collision) writes NOTHING and signals 0 so the caller retries; else
# the previously open code (named by the pointer's stored hash) is deleted, the new record and
# the pointer are written with the same TTL, and 1 is returned.
_MINT_LUA = """
-- conversations:pair_code:mint
local open_key, new_code_key = KEYS[1], KEYS[2]
local new_hash, record_json, ttl, code_prefix = ARGV[1], ARGV[2], tonumber(ARGV[3]), ARGV[4]
if redis.call('EXISTS', new_code_key) == 1 then
  return 0
end
local open_hash = redis.call('GET', open_key)
if open_hash then
  redis.call('DEL', code_prefix .. open_hash)
end
redis.call('SET', new_code_key, record_json, 'EX', ttl)
redis.call('SET', open_key, new_hash, 'EX', ttl)
return 1
"""

# One atomic redeem. KEYS[1]=code record key. ARGV[1]=the sending conversation's JSON. A missing
# record answers {'gone'}. A sender that is the minting conversation (the same target and door
# address, whatever the route) answers {'own'} with the code left open; any other sender deletes the
# record and is answered {'redeemed', record_json}. An api address's identity is JSON null on both sides.
_REDEEM_LUA = """
-- conversations:pair_code:redeem
local raw = redis.call('GET', KEYS[1])
if not raw then
  return {'gone'}
end
local minting, sender = cjson.decode(raw), cjson.decode(ARGV[1])
local own = true
for _, term in ipairs({'target_kind', 'target_name', 'door', 'our_identity', 'address'}) do
  own = own and minting[term] == sender[term]
end
if own then
  return {'own'}
end
redis.call('DEL', KEYS[1])
return {'redeemed', raw}
"""


@dataclass(frozen=True)
class MintingConversation:
    """The conversation a pair code was minted in.

    Everything the redeem side needs to write a complete
    :class:`~tai42_contract.conversations.PersonAddress` for it and know its target. ``route_name``
    is included because every mint site has just resolved its route, and the redeem side would
    otherwise have no route to attribute the minting address to.
    """

    target_kind: ConversationTargetKind
    target_name: str
    route_name: str
    door: ConversationDoor
    our_identity: str | None
    address: str

    def as_json(self) -> str:
        """The conversation as the store's scripts read it."""
        return json.dumps(asdict(self), separators=(",", ":"))


def _generate_code() -> str:
    # Drawn from the ``secrets`` CSPRNG.
    body = "".join(secrets.choice(PAIR_CODE_ALPHABET) for _ in range(PAIR_CODE_BODY_LENGTH))
    return f"{PAIR_CODE_PREFIX}{body}"


class ConversationPairCodeStore:
    """The Redis-backed single-use pair-code store.

    Construction refuses with a loud 501 without the redis conversations backend — a minted code
    must outlive the minting request in durable state, never per-worker memory.
    """

    def __init__(self, settings: ConversationsSettings) -> None:
        """Bind ``settings``, refusing with a loud 501 when no durable redis backend is configured."""
        if settings.in_memory:
            raise NotSupportedError(_NO_BACKEND)
        self.settings = settings

    async def mint(self, conversation: MintingConversation, ttl_seconds: int) -> tuple[str, datetime]:
        """Mint a FRESH code for ``conversation``, valid ``ttl_seconds``, and return ``(code, expires_at)``.

        Any code already open for the conversation is rotated out. The raw code is returned once
        here and never kept by this store; only its sha256 keys the record.
        """
        dak = _door_address_key(
            door=conversation.door,
            our_identity=conversation.our_identity,
            address=conversation.address,
        )
        open_key = self.settings.keyspace.open_code_key(conversation.target_kind, conversation.target_name, dak)
        record_json = conversation.as_json()
        async with client_ctx(RedisClient, self.settings.redis) as r:
            for _attempt in range(2):
                code = _generate_code()
                code_hash = hash_api_key(code)
                written = await eval_script(
                    r,
                    _MINT_LUA,
                    2,
                    open_key,
                    self.settings.keyspace.pair_code_key(code_hash),
                    code_hash,
                    record_json,
                    str(ttl_seconds),
                    self.settings.keyspace.pair_code_key_prefix,
                )
                if written:
                    expires_at = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
                    return code, expires_at
        raise RuntimeError("conversations: pair code collided twice on mint; refusing to retry further")

    async def redeem(self, code: str, sender: MintingConversation) -> MintingConversation:
        """Burn ``code``, sent in the conversation ``sender``, and return the conversation it was minted in.

        One atomic step, so exactly one caller wins under concurrency. Unknown, expired, and
        already-redeemed all raise the UNIFORM :class:`PairCodeInvalidError` (no oracle). A live code
        sent back in the conversation it was minted in raises :class:`PairCodeOwnConversationError`
        and stays open.
        """
        async with client_ctx(RedisClient, self.settings.redis) as r:
            result = await eval_script(
                r, _REDEEM_LUA, 1, self.settings.keyspace.pair_code_key(hash_api_key(code)), sender.as_json()
            )
        status = redis_text(result[0])
        if status == "redeemed":
            return MintingConversation(**json.loads(redis_text(result[1])))
        if status == "own":
            raise PairCodeOwnConversationError("the pair code was minted in the conversation that sent it")
        if status == "gone":
            raise PairCodeInvalidError(_INVALID_CODE)
        raise RuntimeError(f"conversations: pair code redeem returned an unexpected status {status!r}")
