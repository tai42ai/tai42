"""The api-key lifecycle — mint, edit, re-mint and revoke orchestrated across the backends.

Every policy op lands in the Postgres store (the ``pg`` fake); the api-key IDENTITY
record is owned by a stub :class:`ApiKeyIdentityProvider`; and the live context + version
counter live on the ``FakeRedis``. These tests cover the fail-closed mint/revoke order,
the owner-required mint (every key belongs to a principal), the ``_UNSET`` partial policy
edit, a key description's check and write, the orphan re-mint, and the version bump each lifecycle writer
makes — not the store SQL (that is ``test_store.py``).
"""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.template import TemplatedText
from tai42_kit.time_testing import park_until, wait_reached

from tai42_skeleton.access_control import api_key_lifecycle, management, policy_version
from tai42_skeleton.access_control.settings import access_control_settings

from .conftest import ACL_MATCH, OWNER, FakeAccessControlPg, FakeRedis, SpyApiKeyProvider, install_access_control_redis

S = access_control_settings()

pytestmark = pytest.mark.usefixtures("seed_owner", "process_app_bound")


def _ctx_key(user_id: str) -> str:
    return f"{S.context_prefix}{user_id}"


# -- mint ----------------------------------------------------------------------


async def test_mint_provisions_key_writes_policy_and_writes_no_context(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    await management.add_url_to_scope("scope-a", "/a")
    raw_key, body, key_fingerprint = await api_key_lifecycle.add_user_api_key(
        "u1", "desc", ["scope-a"], owner_user_id=OWNER
    )
    assert raw_key == "sk-u1"
    # 1. provider owns the identity record; 2. policy row in PG. Mint writes NO
    # context — the live-context hash is created by the first counter write, so an
    # absent hash is the correct empty starting state.
    assert provider.identities == {"u1": "desc"}
    assert pg.policy("u1")["scopes"] == ["scope-a"]
    assert body["scopes"] == ["scope-a"]
    # Every mint stamps a fresh per-mint fingerprint into policy_data, returned alongside.
    assert key_fingerprint
    assert body["policy_data"][KEY_FINGERPRINT_CLAIM] == key_fingerprint
    assert _ctx_key("u1") not in redis._hashes


async def test_mint_requires_an_existing_enabled_owner_principal(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    # Every api key belongs to a principal. An empty owner, an unknown owner, and a
    # disabled owner each raise loudly BEFORE the provider mints anything.
    with pytest.raises(ValueError, match="owner_user_id is required"):
        await api_key_lifecycle.add_user_api_key("k", "d", ["*"], owner_user_id="")
    with pytest.raises(ValueError, match="does not exist"):
        await api_key_lifecycle.add_user_api_key("k", "d", ["*"], owner_user_id="ghost")
    pg.add_principal("off", disabled=True)
    with pytest.raises(ValueError, match="disabled"):
        await api_key_lifecycle.add_user_api_key("k", "d", ["*"], owner_user_id="off")
    assert provider.provision_calls == []
    assert pg.policy("k") is None


async def test_mint_for_a_disabled_owner_admitted_only_when_the_caller_allows_it(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    # The backup restore re-mints an archived key whose owner the archive holds disabled;
    # the owner stays disabled and the key mints onto it.
    pg.add_principal("off", disabled=True)
    raw_key, body, _fingerprint = await api_key_lifecycle.add_user_api_key(
        "k", "d", ["*"], owner_user_id="off", owner_may_be_disabled=True
    )
    assert raw_key == "sk-k"
    assert body["policy_data"][OWNER_USER_ID_CLAIM] == "off"
    assert pg.principal("off")["disabled"] is True
    # An unknown owner is refused whatever the caller allows.
    with pytest.raises(ValueError, match="does not exist"):
        await api_key_lifecycle.add_user_api_key("k2", "d", ["*"], owner_user_id="ghost", owner_may_be_disabled=True)


async def test_mint_rejects_unknown_scope_before_provisioning(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    with pytest.raises(ValueError, match="does not exist"):
        await api_key_lifecycle.add_user_api_key("u1", "desc", ["ghost"], owner_user_id=OWNER)
    # The pre-check fires BEFORE the provider mints anything — no half-provisioned key.
    assert provider.provision_calls == []
    assert pg.policy("u1") is None


async def test_mint_accepts_universal_wildcard_scope(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    # "*" names no routed scope, so the typo guard must NOT 400 a wildcard mint: the
    # policy stores ["*"] and the mint still stamps a fresh per-mint fingerprint.
    raw_key, body, key_fingerprint = await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    assert raw_key == "sk-u1"
    assert pg.policy("u1")["scopes"] == ["*"]
    assert body["scopes"] == ["*"]
    assert key_fingerprint
    assert body["policy_data"][KEY_FINGERPRINT_CLAIM] == key_fingerprint


async def test_mint_still_rejects_a_typo_scope_alongside_the_wildcard(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    # The wildcard skip does not disable the guard: a typo naming no route still raises.
    with pytest.raises(ValueError, match="does not exist"):
        await api_key_lifecycle.add_user_api_key("u1", "desc", ["*", "ghost"], owner_user_id=OWNER)
    assert provider.provision_calls == []
    assert pg.policy("u1") is None


async def test_mint_rejects_duplicate_user_before_provisioning(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    pg.add_policy("u1", scopes=[])
    with pytest.raises(ValueError, match="already in use"):
        await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    assert provider.provision_calls == []


async def test_the_refusal_of_an_id_in_use_says_who_holds_it_and_what_helps(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    pg.add_policy("person", scopes=["*"])
    with pytest.raises(ValueError, match="in use") as account:
        await api_key_lifecycle.add_user_api_key("person", "d", ["*"], owner_user_id=OWNER)
    assert str(account.value) == (
        "user id 'person' is already in use by an account; choose another user id for the key"
    )
    await api_key_lifecycle.add_user_api_key("u1", "d", ["*"], owner_user_id=OWNER)
    with pytest.raises(ValueError, match="in use") as key:
        await api_key_lifecycle.add_user_api_key("u1", "d", ["*"], owner_user_id=OWNER)
    assert str(key.value) == (
        "user id 'u1' is already in use by an api key; to replace that key, revoke it, then create it again"
    )


async def test_mint_rejects_a_user_id_in_the_platform_s_provenance_namespace_before_provisioning(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    # An answer records the acting key's user id: one under the platform's provenance namespace would read as the
    # platform's expiry or cancel.
    with pytest.raises(ValueError, match="user id 'system:cancel' lies in the platform's reserved 'system:' namespace"):
        await api_key_lifecycle.add_user_api_key("system:cancel", "desc", ["*"], owner_user_id=OWNER)
    assert provider.provision_calls == []
    assert pg.policy("system:cancel") is None


async def test_mint_step2_failure_raises_and_leaves_key_policy_less(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    # A policy-write failure AFTER the key is provisioned raises loudly, naming the
    # revoke-then-remint recovery. The key exists but is denied everything.
    pg.fault = ("INSERT INTO access_control_policies", RuntimeError("pg down"))
    with pytest.raises(RuntimeError, match="revoke_api_key"):
        await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    assert provider.identities == {"u1": "desc"}  # key provisioned
    assert pg.policy("u1") is None  # but no policy


async def test_revoke_then_remint_recovery_succeeds(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    # Step-2 failure leaves the key policy-less; the documented recovery is
    # revoke-then-remint, which then succeeds with a fresh key.
    pg.fault = ("INSERT INTO access_control_policies", RuntimeError("pg down"))
    with pytest.raises(RuntimeError):
        await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    pg.fault = None
    assert await api_key_lifecycle.revoke_api_key("u1") is True
    raw_key, _body, _fingerprint = await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    assert raw_key == "sk-u1"
    assert pg.policy("u1") is not None


async def test_revoke_then_remint_mints_a_fresh_fingerprint(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    # A revoke deletes the policy row, fingerprint and all, so a remint of the same
    # user_id writes a brand-new one that no old binding can match.
    _raw, _body, first = await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    assert await api_key_lifecycle.revoke_api_key("u1") is True
    _raw2, body2, second = await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    assert first != second
    assert body2["policy_data"][KEY_FINGERPRINT_CLAIM] == second


async def test_plain_remint_of_same_user_raises_duplicate(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    # NOT idempotent: a plain retry hits the duplicate-user guard.
    with pytest.raises(ValueError, match="already in use"):
        await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)


async def test_owner_threaded_to_provision_and_written_to_policy(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    pg.add_principal("owner-1", kind="service", display_name="svc")
    _raw, body, _fingerprint = await api_key_lifecycle.add_user_api_key("k1", "desc", ["*"], owner_user_id="owner-1")
    # Owner reaches the provider (identity-claim home) as a keyword arg ...
    assert provider.provision_owners["k1"] == "owner-1"
    # ... and is dual-homed into the committed policy_data (management/listing home).
    assert body["policy_data"][OWNER_USER_ID_CLAIM] == "owner-1"
    assert pg.policy("k1")["policy_data"][OWNER_USER_ID_CLAIM] == "owner-1"


# -- revoke --------------------------------------------------------------------


async def test_revoke_leaves_nothing_of_the_key(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    # An external metering writer accrued live counters into the context hash.
    redis._hashes[_ctx_key("u1")] = {"used": "9"}
    assert await api_key_lifecycle.revoke_api_key("u1") is True
    # Policy row gone (PG), key record gone (provider), context hash deleted (Redis).
    assert pg.policy("u1") is None
    assert provider.identities == {}
    assert _ctx_key("u1") not in redis._hashes


async def test_revoke_bumps_the_policy_version_once_the_rights_are_gone(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, monkeypatch
) -> None:
    # The policy cache is keyed on (user_id, version), so a warm slot keeps serving the
    # revoked key until the version moves: the bump follows the emptied row at once.
    settings = access_control_settings()
    await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    before = redis._strings.get(settings.policy_version_key)

    async def _boom(*_a, **_k):
        raise RuntimeError("redis down")

    monkeypatch.setattr(redis, "delete", _boom)
    with pytest.raises(RuntimeError, match="redis down"):
        await api_key_lifecycle.revoke_api_key("u1")

    assert pg.policy("u1")["scopes"] == []
    assert int(redis._strings[settings.policy_version_key]) > int(before or 0)


async def test_revoke_unknown_user_returns_false(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    assert await api_key_lifecycle.revoke_api_key("missing") is False


async def test_revoke_leaves_a_policy_row_that_was_never_a_key_untouched(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    # Role assignment provisions policy rows this surface does not own; the identity
    # record is the only existence signal of a MINTED key.
    pg.add_policy("account-user", scopes=["hooks"])
    assert await api_key_lifecycle.revoke_api_key("account-user") is False
    assert pg.policy("account-user") is not None


async def test_revoke_that_cannot_empty_the_rights_raises_with_the_key_untouched(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    _raw, body, _fingerprint = await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    pg.fault = ("UPDATE access_control_policies", RuntimeError("pg down"))
    with pytest.raises(RuntimeError, match="pg down"):
        await api_key_lifecycle.revoke_api_key("u1")
    # The rights go FIRST, so a failure there leaves the whole key standing.
    assert provider.identities == {"u1": "desc"}
    assert pg.policy_body("u1") == body


@pytest.mark.parametrize(
    ("step", "identity_lost"),
    [
        ("version", False),
        ("counters", False),
        ("identity", False),
        ("row", False),
        ("version", True),
        ("counters", True),
        ("row", True),
    ],
)
async def test_a_revoke_that_fails_at_any_step_leaves_no_right_and_is_finished_by_a_repeat(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    redis: FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    identity_lost: bool,
) -> None:
    _raw, _body, fingerprint = await api_key_lifecycle.add_user_api_key(
        "u1", "desc", ["*"], {"tier": "x"}, TemplatedText(content="true"), owner_user_id=OWNER
    )
    redis._hashes[_ctx_key("u1")] = {"used": "9"}
    if identity_lost:
        provider.identities.clear()

    async def _down(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("store down")

    with monkeypatch.context() as fault:
        if step == "version":
            fault.setattr(policy_version, "bump_policy_version", _down)
        elif step == "counters":
            fault.setattr(redis, "delete", _down)
        elif step == "identity":
            fault.setattr(provider, "revoke", _down)
        else:
            fault.setattr(pg, "fault", ("DELETE FROM access_control_policies", RuntimeError("store down")))
        with pytest.raises(RuntimeError, match="store down"):
            await api_key_lifecycle.revoke_api_key("u1")

    # No right is left, and the row still says whose key this was: whoever may revoke it can repeat.
    assert pg.policy_body("u1") == {
        "scopes": [],
        "policy_data": {KEY_FINGERPRINT_CLAIM: fingerprint, OWNER_USER_ID_CLAIM: OWNER},
        "condition": None,
    }
    version = redis.policy_version()
    assert await api_key_lifecycle.revoke_api_key("u1") is True
    assert redis.policy_version() > version
    assert pg.policy("u1") is None
    assert provider.identities == {}
    assert _ctx_key("u1") not in redis._hashes
    assert await api_key_lifecycle.revoke_api_key("u1") is False


async def test_a_revoke_overtaken_by_another_revoke_and_a_new_key_leaves_the_new_key_whole(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    await api_key_lifecycle.add_user_api_key("u1", "old", ["*"], owner_user_id=OWNER)
    revoked, answered = asyncio.Event(), asyncio.Event()
    provider_revoke = provider.revoke

    async def _revoke_with_a_slow_reply(user_id: str) -> bool:
        existed = await provider_revoke(user_id)
        revoked.set()
        await park_until(answered)
        return existed

    monkeypatch.setattr(provider, "revoke", _revoke_with_a_slow_reply)
    slow = asyncio.create_task(api_key_lifecycle.revoke_api_key("u1"))
    await wait_reached(revoked, "the first revoke's withdrawal of the old identity")
    assert await api_key_lifecycle.revoke_api_key("u1") is True
    _raw, body, _fingerprint = await api_key_lifecycle.add_user_api_key("u1", "new", ["*"], owner_user_id=OWNER)
    answered.set()

    assert await slow is True
    assert provider.identities == {"u1": "new"}
    assert pg.policy_body("u1") == body


async def test_revoke_failed_context_delete_raises(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, monkeypatch
) -> None:
    plain = FakeRedis(strings={})
    install_access_control_redis(monkeypatch, plain)
    await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    # Now make the context delete fail: an orphaned context hash would corrupt a
    # future remint, so the failure must surface loudly.
    broken = FakeRedis(hashes={_ctx_key("u1"): {"used": "1"}})

    async def _boom(*_a, **_k):
        raise RuntimeError("redis down")

    broken.delete = _boom  # type: ignore[method-assign]
    install_access_control_redis(monkeypatch, broken)
    with pytest.raises(RuntimeError, match="redis down"):
        await api_key_lifecycle.revoke_api_key("u1")
    # The identity record outlives the fault, so the retry reaches the context delete
    # instead of leaving a hash that would corrupt the next remint of the same id.
    assert provider.identities == {"u1": "desc"}
    install_access_control_redis(monkeypatch, plain)
    plain._hashes[_ctx_key("u1")] = {"used": "1"}
    assert await api_key_lifecycle.revoke_api_key("u1") is True
    assert _ctx_key("u1") not in plain._hashes
    assert provider.identities == {}


async def test_remint_after_revoke_starts_with_fresh_context(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    redis._hashes[_ctx_key("u1")] = {"used": "99"}  # simulate accrued counters
    await api_key_lifecycle.revoke_api_key("u1")
    assert _ctx_key("u1") not in redis._hashes
    await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    # A remint of the reused id starts fresh: no seed, no hash — an absent hash is
    # the empty live view, never inheriting the dead key's counters.
    assert _ctx_key("u1") not in redis._hashes


# -- edit: the policy ----------------------------------------------------------


async def test_edit_explicit_null_clears_policy_fields(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    _raw, _body, fingerprint = await api_key_lifecycle.add_user_api_key(
        "u1", "desc", ["*"], policy_data={"k": 1}, condition=TemplatedText(content=".c"), owner_user_id=OWNER
    )
    updated = await api_key_lifecycle.edit_user_payload("u1", policy_data=None, condition=None)
    assert updated is not None
    # The explicit clear drops the caller's policy_data but preserves the server-owned,
    # immutable anchors an edit never touches: the per-mint fingerprint and the owner claim.
    assert updated["policy_data"] == {KEY_FINGERPRINT_CLAIM: fingerprint, OWNER_USER_ID_CLAIM: OWNER}
    assert updated["condition"] is None


async def test_edit_rejects_unknown_scope(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    with pytest.raises(ValueError, match="does not exist"):
        await api_key_lifecycle.edit_user_payload("u1", scopes=["ghost"])


# -- edit: the description -----------------------------------------------------


async def test_a_key_description_is_written_to_the_identity_record_alone(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, bumps: list[int]
) -> None:
    _raw, body, _fingerprint = await api_key_lifecycle.add_user_api_key("u1", "old", ["*"], owner_user_id=OWNER)
    bumps.clear()
    assert await api_key_lifecycle.write_key_description("u1", "new") is True
    assert provider.identities == {"u1": "new"}
    assert pg.policy_body("u1") == body
    assert bumps == []


async def test_a_key_description_with_no_identity_record_is_not_written(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    assert await api_key_lifecycle.write_key_description("u1", "new") is False
    assert provider.identities == {}


async def test_a_live_key_and_an_unknown_id_are_not_refused_a_description(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    await api_key_lifecycle.add_user_api_key("u1", "old", ["*"], owner_user_id=OWNER)
    api_key_lifecycle.refuse_undescribable("u1", await management.api_key_state("u1"))
    api_key_lifecycle.refuse_undescribable("missing", await management.api_key_state("missing"))


@pytest.mark.parametrize("is_principal", [True, False])
async def test_an_id_no_key_was_minted_on_is_refused_a_description_as_no_api_key(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, is_principal: bool
) -> None:
    if is_principal:
        pg.add_principal("p1")
    pg.add_policy("p1", scopes=["*"])
    with pytest.raises(ValueError, match="not an api key") as refused:
        api_key_lifecycle.refuse_undescribable("p1", await management.api_key_state("p1"))
    assert str(refused.value) == (
        "user id 'p1' is not an api key: no key was minted on it, so it has no key description to edit; "
        "a principal's display name is changed through the principals door"
    )


# -- orphaned policy rows (partial-restore state) ------------------------------


async def test_revoke_clears_an_orphan_without_calling_the_provider(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    pg.add_policy("orphan", scopes=[], policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    redis._hashes[_ctx_key("orphan")] = {"used": "3"}
    # An orphan has no identity record to revoke: the policy row and context hash are
    # cleared, True is returned, and the provider is never called.
    assert await api_key_lifecycle.revoke_api_key("orphan") is True
    assert pg.policy("orphan") is None
    assert _ctx_key("orphan") not in redis._hashes
    assert provider.revoke_calls == []


async def test_mint_on_an_orphaned_id_raises_naming_the_orphan_case(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    pg.add_policy("orphan", scopes=[], policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    with pytest.raises(ValueError, match="orphaned policy row"):
        await api_key_lifecycle.add_user_api_key("orphan", "d", ["*"], owner_user_id=OWNER)
    # No auto-heal: the provider mints nothing on a plain mint over an orphan.
    assert provider.provision_calls == []


async def test_an_orphan_is_refused_a_description_in_the_mint_s_words(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    pg.add_policy("orphan", scopes=[], policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    with pytest.raises(ValueError, match="orphaned policy row") as minted:
        await api_key_lifecycle.add_user_api_key("orphan", "d", ["*"], owner_user_id=OWNER)
    with pytest.raises(ValueError, match="orphaned policy row") as refused:
        api_key_lifecycle.refuse_undescribable("orphan", await management.api_key_state("orphan"))
    assert str(refused.value) == str(minted.value)


async def test_edit_of_an_orphan_s_policy_alone_lands(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, bumps: list[int]
) -> None:
    pg.add_policy("orphan", scopes=[], policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    updated = await api_key_lifecycle.edit_user_payload("orphan", scopes=["*"])
    assert updated == {"scopes": ["*"], "policy_data": {KEY_FINGERPRINT_CLAIM: "fp"}, "condition": None}
    assert pg.policy_body("orphan") == updated
    assert bumps == [1]


async def test_remint_orphan_rehomes_the_owner_and_leaves_the_policy_byte_equal(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    owner = "owner-1"
    policy_data = {KEY_FINGERPRINT_CLAIM: "fp-1", OWNER_USER_ID_CLAIM: owner}
    body_before = {"scopes": ["s"], "policy_data": policy_data, "condition": None}
    pg.add_policy("orphan", scopes=["s"], policy_data=dict(policy_data))

    raw = await api_key_lifecycle.remint_orphaned_api_key("orphan", "restored")
    assert raw == "sk-orphan"
    # A fresh identity record exists, carrying the owner claim re-homed from the policy.
    assert provider.identities["orphan"] == "restored"
    assert provider.provision_owners["orphan"] == owner
    # The policy row is untouched: scopes, condition, fingerprint and owner all byte-equal.
    assert pg.policy_body("orphan") == body_before


async def test_remint_orphan_with_no_owner_claim_raises(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    # A minted policy row with no owner claim is an ownerless key row: a re-mint has no
    # principal to re-home onto, so it raises loudly.
    pg.add_policy("orphan", scopes=["s"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-1"})
    with pytest.raises(ValueError, match="ownerless key row"):
        await api_key_lifecycle.remint_orphaned_api_key("orphan", "restored")
    assert provider.provision_calls == []


async def test_remint_refuses_an_orphan_whose_revoke_was_left_half_finished(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    await api_key_lifecycle.add_user_api_key("u1", "d", ["*"], owner_user_id=OWNER)
    pg.fault = ("DELETE FROM access_control_policies", RuntimeError("pg down"))
    with pytest.raises(RuntimeError, match="pg down"):
        await api_key_lifecycle.revoke_api_key("u1")
    pg.fault = None
    # The emptied row grants nothing, so a key minted onto it would open no door.
    with pytest.raises(ValueError, match="holds no scope and no condition"):
        await api_key_lifecycle.remint_orphaned_api_key("u1", "restored")
    assert provider.identities == {}


async def test_remint_refuses_a_non_orphaned_state(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    await api_key_lifecycle.add_user_api_key("live", "d", ["*"], owner_user_id=OWNER)
    with pytest.raises(ValueError, match="not an orphaned"):
        await api_key_lifecycle.remint_orphaned_api_key("live", "x")
    # No second provision on the refusal (only the original live mint).
    assert provider.provision_calls == ["live"]


# -- lifecycle writers invalidate the policy cache -----------------------------


async def test_add_user_api_key_bumps_once_after_the_policy_write(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, bumps: list[int]
) -> None:
    await api_key_lifecycle.add_user_api_key("u1", "d", ["*"], owner_user_id=OWNER)
    assert bumps == [1]


async def test_add_user_api_key_refused_does_not_bump(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, bumps: list[int]
) -> None:
    with pytest.raises(ValueError, match="does not exist"):
        await api_key_lifecycle.add_user_api_key("u1", "d", ["scope-ghost"], owner_user_id=OWNER)
    assert bumps == []


async def test_edit_user_payload_bumps_once_and_not_for_an_unknown_user(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, bumps: list[int]
) -> None:
    assert await api_key_lifecycle.edit_user_payload("ghost", scopes=[]) is None
    assert bumps == []
    await api_key_lifecycle.add_user_api_key("u1", "d", ["*"], owner_user_id=OWNER)
    bumps.clear()
    assert await api_key_lifecycle.edit_user_payload("u1", condition=None) is not None
    assert bumps == [1]


async def test_revoke_bumps_immediately_inside_a_batch(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, bumps: list[int]
) -> None:
    await api_key_lifecycle.add_user_api_key("u1", "d", ["*"], owner_user_id=OWNER)
    bumps.clear()
    async with policy_version.policy_write_batch():
        await api_key_lifecycle.revoke_api_key("u1")
        # The revoke's fail-closed order needs its bump now, not at the batch's end.
        assert bumps == [1]
    assert bumps == [1]


# -- the stored template id a condition names ----------------------------------


async def test_mint_refuses_a_condition_id_the_store_lacks(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, store_holding
) -> None:
    store_holding()
    with pytest.raises(ValueError, match=ACL_MATCH):
        await api_key_lifecycle.add_user_api_key(
            "u1", "d", [], condition=TemplatedText(id="jq/acl"), owner_user_id=OWNER
        )
    assert provider.identities == {}
    assert pg.policy("u1") is None


async def test_edit_refuses_a_supplied_condition_id_the_store_lacks(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, store_holding
) -> None:
    store_holding()
    await api_key_lifecycle.add_user_api_key("u1", "d", ["*"], owner_user_id=OWNER)
    with pytest.raises(ValueError, match=ACL_MATCH):
        await api_key_lifecycle.edit_user_payload("u1", condition=TemplatedText(id="jq/acl"))
    assert pg.policy("u1")["condition"] is None


async def test_an_edit_supplying_no_condition_does_not_read_the_stored_one(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, store_holding
) -> None:
    storage = store_holding("jq/acl")
    await api_key_lifecycle.add_user_api_key("u1", "d", [], condition=TemplatedText(id="jq/acl"), owner_user_id=OWNER)
    storage.items.clear()
    updated = await api_key_lifecycle.edit_user_payload("u1", policy_data={"tier": "x"})
    assert updated is not None
    assert updated["condition"] == {"id": "jq/acl"}
