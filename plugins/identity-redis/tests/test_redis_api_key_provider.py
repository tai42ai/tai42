"""Behavior of ``RedisApiKeyProvider`` against the faked redis seam.

Token validation (RAISES on backend error, ``None`` on unknown token, RAISES on a
resolved record with no owner claim, ``AuthIdentity`` on a stored identity) plus
the provisioning surface (provision requires an owner, always writes the owner
claim, and returns a raw key; a None/empty owner raises before any write; revoke
deletes both; update_description rewrites the stored description; list_identities
enumerates and refuses a claim-less record; healthcheck raises loudly when the
record store is broken).
"""

from __future__ import annotations

import pytest
from redis.exceptions import ResponseError
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_contract.access_control.identity import AuthIdentity
from tai42_kit.access_control.registry import get_identity_provider_factory
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.utils.data.string_util import hash_api_key

from tai42_identity_redis import redis_api_key_provider as provider_module
from tai42_identity_redis.redis_api_key_provider import (
    DuplicateIdentityError,
    OwnerlessIdentityError,
    RedisApiKeyProvider,
)
from tai42_identity_redis.settings import RedisIdentitySettings

from .conftest import FakeRedis

_KEY_PREFIX = "ac:key:"
_REVERSE_PREFIX = "ac:management:key:"


def _record(raw_key: str) -> str:
    """The stored name of ``raw_key``'s identity record under the default prefix."""
    return f"{_KEY_PREFIX}{hash_api_key(raw_key)}"


def _provider(fake: FakeRedis, monkeypatch: pytest.MonkeyPatch, prefix: str = "ac:") -> RedisApiKeyProvider:
    # The provider reads its OWN settings (not the injected object), so drive its
    # behaviour by patching the plugin's cached settings accessor.
    monkeypatch.setattr(provider_module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(provider_module, "redis_identity_settings", lambda: RedisIdentitySettings(key_prefix=prefix))
    return RedisApiKeyProvider(object())


# -- registration hook -------------------------------------------------------


def test_module_registers_redis_provider():
    """Importing the plugin registers ``RedisApiKeyProvider`` as ``"redis"`` in
    the contract's module-level registry, with no app handle involved."""
    assert get_identity_provider_factory("redis") is RedisApiKeyProvider


# -- validate_token ----------------------------------------------------------


async def test_validate_token_returns_identity_on_hit(monkeypatch):
    key = f"{_KEY_PREFIX}{hash_api_key('sk-token')}"
    fake = FakeRedis(
        hashes={key: {"user_id": "u9", OWNER_USER_ID_CLAIM: "owner-9", "description": "d", "email": "x@y"}}
    )
    identity = await _provider(fake, monkeypatch).validate_token("sk-token")
    assert isinstance(identity, AuthIdentity)
    assert identity.user_id == "u9"
    assert identity.claims == {"user_id": "u9", OWNER_USER_ID_CLAIM: "owner-9", "description": "d", "email": "x@y"}


async def test_validate_token_record_without_owner_claim_refused_loudly(monkeypatch):
    """A resolved record carrying a user_id but no owner claim is an invariant breach:
    validation refuses it loudly (RAISES), never resolving it as a valid identity —
    every api key belongs to a principal. The application catches the raise into a
    fail-closed deny."""
    key = f"{_KEY_PREFIX}{hash_api_key('sk-token')}"
    fake = FakeRedis(hashes={key: {"user_id": "u9", "description": "d"}})
    with pytest.raises(OwnerlessIdentityError, match="no owner claim"):
        await _provider(fake, monkeypatch).validate_token("sk-token")


async def test_validate_token_miss_returns_none(monkeypatch):
    assert await _provider(FakeRedis(), monkeypatch).validate_token("sk-token") is None


async def test_validate_token_without_user_id_returns_none(monkeypatch):
    key = f"{_KEY_PREFIX}{hash_api_key('sk-token')}"
    fake = FakeRedis(hashes={key: {"description": "no-user-id"}})
    assert await _provider(fake, monkeypatch).validate_token("sk-token") is None


async def test_validate_token_raises_on_backend_error_fail_closed(monkeypatch):
    """A token-validation backend error fails closed by RAISING (logged at
    source), never by returning ``None`` (a simply-invalid credential)."""
    fake = FakeRedis(raise_hash=RuntimeError("redis down"))
    with pytest.raises(RuntimeError, match="redis down"):
        await _provider(fake, monkeypatch).validate_token("sk-token")


# -- provision ---------------------------------------------------------------


async def test_provision_writes_record_and_reverse_lookup_and_returns_raw_key(monkeypatch):
    fake = FakeRedis()
    provider = _provider(fake, monkeypatch)

    raw_key = await provider.provision("u1", "my key", owner_user_id="owner-1")

    assert raw_key.startswith("sk-")
    hashed = hash_api_key(raw_key)
    # Identity record written as a hash under ac:key:{hash}, carrying the owner claim.
    assert fake._hashes[f"{_KEY_PREFIX}{hashed}"] == {
        "user_id": "u1",
        "description": "my key",
        OWNER_USER_ID_CLAIM: "owner-1",
    }
    # Reverse user_id -> hash lookup written under ac:management:key:{user_id}.
    assert fake._strings[f"{_REVERSE_PREFIX}u1"] == hashed
    # The raw key round-trips back to the stored identity.
    identity = await provider.validate_token(raw_key)
    assert identity is not None
    assert identity.user_id == "u1"


async def test_provision_with_owner_stores_owner_claim(monkeypatch):
    """An owned key writes the owner claim into the identity record under the
    contract's shared claim key, so ``validate_token`` returns it in the claims."""
    fake = FakeRedis()
    provider = _provider(fake, monkeypatch)

    raw_key = await provider.provision("u1", "my key", owner_user_id="owner-7")

    hashed = hash_api_key(raw_key)
    assert fake._hashes[f"{_KEY_PREFIX}{hashed}"] == {
        "user_id": "u1",
        "description": "my key",
        OWNER_USER_ID_CLAIM: "owner-7",
    }
    # The owner claim reaches the identity claims for the backend's attenuation.
    identity = await provider.validate_token(raw_key)
    assert identity is not None
    assert identity.claims[OWNER_USER_ID_CLAIM] == "owner-7"


@pytest.mark.parametrize("owner", ["", None])
async def test_provision_empty_owner_raises_before_any_write(monkeypatch, owner):
    """Every api key belongs to a principal: a None or empty owner is a ``ValueError``
    raised BEFORE any write, so no partial record or reverse lookup is created."""
    fake = FakeRedis()
    provider = _provider(fake, monkeypatch)

    with pytest.raises(ValueError, match="owner_user_id is required"):
        await provider.provision("u1", "my key", owner_user_id=owner)

    # Nothing was written: not the identity record, not the reverse lookup.
    assert fake._hashes == {}
    assert fake._strings == {}


async def test_provision_duplicate_user_raises_and_leaves_first_record(monkeypatch):
    fake = FakeRedis()
    provider = _provider(fake, monkeypatch)

    first_raw = await provider.provision("u1", "first", owner_user_id="owner-1")
    first_hash = hash_api_key(first_raw)

    # A second provision for the same user is rejected atomically — it never writes a
    # second identity record that would be unreachable through the reverse lookup.
    with pytest.raises(DuplicateIdentityError):
        await provider.provision("u1", "second", owner_user_id="owner-1")

    assert fake._strings[f"{_REVERSE_PREFIX}u1"] == first_hash
    assert [k for k in fake._hashes if k.startswith(_KEY_PREFIX)] == [f"{_KEY_PREFIX}{first_hash}"]


async def test_provision_concurrent_write_aborts_exec_then_raises(monkeypatch):
    fake = FakeRedis()
    provider = _provider(fake, monkeypatch)

    # Simulate a concurrent client committing the reverse key inside the WATCH/EXEC
    # window: the first EXEC aborts (WatchError), and the retry re-reads and finds the
    # record now present, so provision raises rather than stranding a second document.
    def concurrent() -> None:
        fake._strings[f"{_REVERSE_PREFIX}u1"] = "concurrent-hash"

    fake.on_first_exec = concurrent
    with pytest.raises(DuplicateIdentityError):
        await provider.provision("u1", "desc", owner_user_id="owner-1")

    # Only the concurrent writer's reverse lookup survives; no orphan identity record
    # was written by the aborted provision.
    assert fake._strings[f"{_REVERSE_PREFIX}u1"] == "concurrent-hash"
    assert not [k for k in fake._hashes if k.startswith(_KEY_PREFIX)]


async def test_provision_whose_write_landed_and_whose_reply_was_lost_returns_the_key(monkeypatch):
    """redis-py answers a connection lost during a watched EXEC with ``WatchError``, the write landed or not."""
    fake = FakeRedis()
    provider = _provider(fake, monkeypatch)
    fake.lose_first_exec_reply = True

    raw_key = await provider.provision("u1", "my key", owner_user_id="owner-1")

    assert fake.lose_first_exec_reply is False
    identity = await provider.validate_token(raw_key)
    assert identity is not None
    assert identity.user_id == "u1"
    assert list(fake._hashes) == [_record(raw_key)]


# -- revoke ------------------------------------------------------------------


async def test_revoke_deletes_record_and_reverse_lookup(monkeypatch):
    fake = FakeRedis()
    provider = _provider(fake, monkeypatch)
    raw_key = await provider.provision("u1", "d", owner_user_id="owner-1")
    hashed = hash_api_key(raw_key)

    assert await provider.revoke("u1") is True
    assert f"{_KEY_PREFIX}{hashed}" not in fake._hashes
    assert f"{_REVERSE_PREFIX}u1" not in fake._strings
    # The revoked key no longer authenticates.
    assert await provider.validate_token(raw_key) is None


async def test_revoke_overtaken_by_another_revoke_and_a_new_key_leaves_the_new_key_whole(monkeypatch):
    fake = FakeRedis()
    provider = _provider(fake, monkeypatch)
    old_key = await provider.provision("u1", "old", owner_user_id="owner-1")
    new_hash = hash_api_key("sk-new")
    new_record = {"user_id": "u1", "description": "new", OWNER_USER_ID_CLAIM: "owner-1"}

    def overtaken() -> None:
        del fake._hashes[_record(old_key)]
        fake._hashes[_record("sk-new")] = dict(new_record)
        fake._strings[f"{_REVERSE_PREFIX}u1"] = new_hash

    fake.on_first_exec = overtaken

    assert await provider.revoke("u1") is True
    assert fake._hashes == {_record("sk-new"): new_record}
    assert fake._strings == {f"{_REVERSE_PREFIX}u1": new_hash}


async def test_revoke_whose_reply_was_lost_tells_the_key_it_deleted_existed(monkeypatch):
    fake = FakeRedis()
    provider = _provider(fake, monkeypatch)
    await provider.provision("u1", "d", owner_user_id="owner-1")
    fake.lose_first_exec_reply = True

    assert await provider.revoke("u1") is True
    assert (fake._hashes, fake._strings) == ({}, {})


async def test_revoke_unknown_user_returns_false(monkeypatch):
    assert await _provider(FakeRedis(), monkeypatch).revoke("nobody") is False


# -- update_description ------------------------------------------------------


async def test_update_description_rewrites_stored_description(monkeypatch):
    fake = FakeRedis()
    provider = _provider(fake, monkeypatch)
    raw_key = await provider.provision("u1", "old", owner_user_id="owner-1")
    hashed = hash_api_key(raw_key)

    assert await provider.update_description("u1", "new") is True
    record = fake._hashes[f"{_KEY_PREFIX}{hashed}"]
    # Only ``description`` is overwritten; ``user_id`` and the owner claim are left untouched.
    assert record == {"user_id": "u1", "description": "new", OWNER_USER_ID_CLAIM: "owner-1"}


async def test_update_description_unknown_user_returns_false(monkeypatch):
    assert await _provider(FakeRedis(), monkeypatch).update_description("nobody", "x") is False


async def test_update_description_dangling_reverse_lookup_returns_false(monkeypatch):
    """A reverse lookup pointing at a missing identity document (a corrupted
    store) is a miss, not a crash: return ``False``."""
    fake = FakeRedis(strings={f"{_REVERSE_PREFIX}u1": "deadhash"})
    assert await _provider(fake, monkeypatch).update_description("u1", "x") is False


@pytest.mark.parametrize("record_alone", [True, False])
async def test_update_description_record_lost_before_the_write_returns_false(monkeypatch, record_alone):
    """A record that goes between the read and the write is a miss: ``False``, and no record is made of the
    description alone."""
    fake = FakeRedis()
    provider = _provider(fake, monkeypatch)
    await provider.provision("u1", "old", owner_user_id="owner-1")
    read = fake.hgetall

    async def read_then_lose(key):
        record = await read(key)
        fake._hashes.pop(key, None)
        if not record_alone:
            fake._strings.pop(f"{_REVERSE_PREFIX}u1", None)
        return record

    monkeypatch.setattr(fake, "hgetall", read_then_lose)
    assert await provider.update_description("u1", "new") is False
    assert fake._hashes == {}


async def test_update_description_record_without_owner_claim_raises(monkeypatch):
    """A present record carrying no owner claim is an invariant breach: editing its
    description refuses loudly rather than rewriting corrupt storage in place."""
    fake = FakeRedis(
        strings={f"{_REVERSE_PREFIX}u1": "h1"},
        hashes={f"{_KEY_PREFIX}h1": {"user_id": "u1", "description": "old"}},
    )
    with pytest.raises(OwnerlessIdentityError, match="no owner claim"):
        await _provider(fake, monkeypatch).update_description("u1", "new")


# -- has_identity ------------------------------------------------------------


async def test_has_identity_reads_one_user_s_record_alone(monkeypatch):
    """Another user's record, one without its owner claim among them, is never read."""
    fake = FakeRedis(hashes={f"{_KEY_PREFIX}bad": {"user_id": "u2", "description": "two"}})
    provider = _provider(fake, monkeypatch)
    hashed = hash_api_key(await provider.provision("u1", "d", owner_user_id="owner-1"))
    stored = fake.hgetall
    read: list[str] = []

    async def watched(key):
        read.append(key)
        return await stored(key)

    monkeypatch.setattr(fake, "hgetall", watched)
    assert await provider.has_identity("u1") is True
    assert await provider.has_identity("nobody") is False
    assert read == [f"{_KEY_PREFIX}{hashed}"]


async def test_has_identity_dangling_reverse_lookup_returns_false(monkeypatch):
    fake = FakeRedis(strings={f"{_REVERSE_PREFIX}u1": "deadhash"})
    assert await _provider(fake, monkeypatch).has_identity("u1") is False


async def test_has_identity_record_without_owner_claim_raises(monkeypatch):
    fake = FakeRedis(
        strings={f"{_REVERSE_PREFIX}u1": "h1"},
        hashes={f"{_KEY_PREFIX}h1": {"user_id": "u1", "description": "old"}},
    )
    with pytest.raises(OwnerlessIdentityError, match="no owner claim"):
        await _provider(fake, monkeypatch).has_identity("u1")


# -- list_identities ---------------------------------------------------------


async def test_list_identities_enumerates_stored_records(monkeypatch):
    fake = FakeRedis(
        hashes={
            _record("k1"): {"user_id": "u1", OWNER_USER_ID_CLAIM: "owner-1", "description": "one"},
            _record("k2"): {"user_id": "u2", OWNER_USER_ID_CLAIM: "owner-2", "description": "two"},
            # A record missing a user_id is skipped, not enumerated.
            _record("k3"): {"description": "orphan"},
            # An empty record (a key deleted between SCAN and read) is skipped too.
            _record("k4"): {},
        }
    )
    identities = await _provider(fake, monkeypatch).list_identities()
    assert sorted(identities) == [("u1", "one"), ("u2", "two")]


async def test_list_identities_record_without_owner_claim_raises(monkeypatch):
    """An enumerated record carrying a user_id but no owner claim is an invariant
    breach: the enumeration refuses it loudly rather than silently omitting it (which
    would misread as an orphaned key)."""
    fake = FakeRedis(
        hashes={
            _record("k1"): {"user_id": "u1", OWNER_USER_ID_CLAIM: "owner-1", "description": "one"},
            _record("k2"): {"user_id": "u2", "description": "two"},
        }
    )
    with pytest.raises(OwnerlessIdentityError, match="no owner claim"):
        await _provider(fake, monkeypatch).list_identities()


# -- the key prefix ----------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "second"),
    [("one:", "two:"), ("ac:", "ac:key:"), ("ac:", "ac:management:"), ("a*:", "ab:"), ("[ab]:", "a:")],
)
async def test_two_prefixes_on_one_redis_share_no_entry(monkeypatch, first, second):
    """Each provider mints, lists, edits and revokes the same user id for itself, one prefix beginning with
    the other or matching it as a glob included."""
    fake = FakeRedis()
    one, two = _provider(fake, monkeypatch, first), _provider(fake, monkeypatch, second)

    first_key = await one.provision("bot", "of one", owner_user_id="owner-1")
    second_key = await two.provision("bot", "of two", owner_user_id="owner-2")
    assert await one.validate_token(second_key) is None
    assert await two.validate_token(first_key) is None
    assert await one.list_identities() == [("bot", "of one")]
    assert await two.list_identities() == [("bot", "of two")]

    assert await one.update_description("bot", "edited") is True
    assert await one.list_identities() == [("bot", "edited")]
    assert await two.list_identities() == [("bot", "of two")]

    assert await one.revoke("bot") is True
    assert await one.has_identity("bot") is False
    assert await one.list_identities() == []
    assert await two.has_identity("bot") is True
    assert await two.validate_token(second_key) is not None
    assert await two.revoke("bot") is True
    assert (fake._strings, fake._hashes) == ({}, {})


async def test_a_changed_prefix_leaves_a_user_id_free_to_mint(monkeypatch):
    fake = FakeRedis()
    old_key = await _provider(fake, monkeypatch, "old:").provision("bot", "d", owner_user_id="owner-1")
    provider = _provider(fake, monkeypatch, "new:")
    assert await provider.validate_token(old_key) is None
    assert await provider.has_identity("bot") is False
    assert await provider.revoke("bot") is False
    new_key = await provider.provision("bot", "d", owner_user_id="owner-1")
    assert await provider.validate_token(new_key) is not None


async def test_every_key_the_provider_names_carries_the_prefix(monkeypatch):
    fake = FakeRedis()
    provider = _provider(fake, monkeypatch, "tenant-x:")
    read: list[str] = []
    stored = fake.hgetall

    async def watched(key):
        read.append(key)
        return await stored(key)

    monkeypatch.setattr(fake, "hgetall", watched)
    await provider.healthcheck()
    await provider.provision("u1", "d", owner_user_id="owner-1")
    names = [*read, *fake._strings, *fake._hashes]
    assert len(names) == 3
    assert all(name.startswith("tenant-x:") for name in names), names


# -- healthcheck -------------------------------------------------------------


async def test_healthcheck_passes_on_reachable_store(monkeypatch):
    """A reachable plain Redis answers the ``HGETALL`` probe (missing key -> ``{}``);
    no raise."""
    assert await _provider(FakeRedis(), monkeypatch).healthcheck() is None


async def test_healthcheck_propagates_redis_errors(monkeypatch):
    """Any Redis error (e.g. auth failure) propagates as itself — a broken identity
    store fails startup loudly, never silently."""
    fake = FakeRedis(raise_hash=ResponseError("NOAUTH Authentication required"))
    with pytest.raises(ResponseError, match="NOAUTH"):
        await _provider(fake, monkeypatch).healthcheck()


# -- readiness_targets -------------------------------------------------------


def test_readiness_targets_declares_the_redis_record_store(monkeypatch):
    """The provider declares its own Redis record store as core's ``/ready`` target:
    the ``"access_control"`` label, kit's ``RedisClient``, and its redis settings."""
    settings = RedisIdentitySettings()
    monkeypatch.setattr(provider_module, "redis_identity_settings", lambda: settings)
    provider = RedisApiKeyProvider(object())

    (target,) = provider.readiness_targets()

    assert target.name == "access_control"
    assert target.client is RedisClient
    # The declared settings are the provider's own redis settings, not a copy.
    assert target.settings is settings.redis
