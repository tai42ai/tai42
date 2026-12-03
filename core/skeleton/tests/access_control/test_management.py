"""The management provisioning surface — scope/route and principal CRUD over the policy store.

Every policy op delegates to the Postgres store (the ``pg`` fake); the api-key IDENTITY
records are owned by a stub :class:`ApiKeyIdentityProvider`; and the version counter
lives on the ``FakeRedis``. These tests cover the first-mintable provider resolution,
the tokens-payload merge, the provisioning-state classification, and the version bump
each CRUD writer makes — not the store SQL (that is ``test_store.py``).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.access_control.identity import AuthIdentity, IdentityProvider
from tai42_contract.template import TemplatedText
from tai42_kit.access_control import registry
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.access_control import api_key_lifecycle, management, policy_version
from tai42_skeleton.access_control.principals_mixin import _PrincipalGuard
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.storage import ownership as ownership_module

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.configuration_race import Pause, lower_to_private, lowering_reads_the_configurations, race_lowering
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.recording_storage import MappedStorage
from .._fakes.stored_file_ownership import (
    HeldStoredFiles,
    MemoryStoredFileOwnership,
    install_held_stored_files,
    stage_another_makers_private_file,
)
from .conftest import ACL_MATCH, OWNER, FakeAccessControlPg, FakeRedis, SpyApiKeyProvider, make_client_ctx

S = access_control_settings()

pytestmark = pytest.mark.usefixtures("seed_owner")


class _ValidatorProvider(IdentityProvider):
    """A non-mintable provider (validates tokens only); never provisions keys."""

    async def validate_token(self, token: str) -> AuthIdentity | None:  # pragma: no cover - unused here
        return None


# -- first-mintable resolution -------------------------------------------------


async def test_first_mintable_provider_chosen(pg: FakeAccessControlPg, redis: FakeRedis, monkeypatch) -> None:
    # A validator-only provider first in the chain is skipped; the second, mintable
    # provider is chosen to provision.
    spy = SpyApiKeyProvider()
    registry._PROVIDERS._generation.committed()["validator"] = lambda _s: _ValidatorProvider()
    registry._PROVIDERS._generation.committed()["mintable"] = lambda _s: spy
    monkeypatch.setenv("ACCESS_CONTROL_AUTH_PROVIDERS", '["validator", "mintable"]')
    reset_all_settings()
    try:
        raw_key, _body, _fingerprint = await api_key_lifecycle.add_user_api_key(
            "u1", "desc", ["*"], owner_user_id=OWNER
        )
        assert raw_key == "sk-u1"
        assert spy.provision_calls == ["u1"]
    finally:
        reset_all_settings()


async def test_no_mintable_provider_raises_typeerror(pg: FakeAccessControlPg, monkeypatch) -> None:
    registry._PROVIDERS._generation.committed()["validator"] = lambda _s: _ValidatorProvider()
    monkeypatch.setenv("ACCESS_CONTROL_AUTH_PROVIDERS", '["validator"]')
    reset_all_settings()
    try:
        with pytest.raises(TypeError, match="no configured identity provider"):
            await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    finally:
        reset_all_settings()


async def test_provider_capabilities_reports_mintability(monkeypatch) -> None:
    registry._PROVIDERS._generation.committed()["validator"] = lambda _s: _ValidatorProvider()
    registry._PROVIDERS._generation.committed()["mintable"] = lambda _s: SpyApiKeyProvider()
    monkeypatch.setenv("ACCESS_CONTROL_AUTH_PROVIDERS", '["validator", "mintable"]')
    reset_all_settings()
    try:
        assert management.provider_capabilities() == [("validator", False), ("mintable", True)]
    finally:
        reset_all_settings()


# -- tokens payload (identity + policy merge) ----------------------------------


async def test_tokens_payload_merges_identity_and_policy(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    _raw, _body, fingerprint = await api_key_lifecycle.add_user_api_key("u1", "desc", ["*"], owner_user_id=OWNER)
    pg.policy("u1")["scopes"] = ["scope-a"]
    payload = await management.get_all_existing_tokens_payload()
    assert payload == [
        {
            "user_id": "u1",
            "description": "desc",
            "scopes": ["scope-a"],
            "policy_data": {KEY_FINGERPRINT_CLAIM: fingerprint, OWNER_USER_ID_CLAIM: OWNER},
            "condition": None,
            "orphaned": False,
        }
    ]


async def test_tokens_payload_skips_reserved_and_falsy(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    provider.identities = {"__root__": "root", "": "blank", "u1": "desc"}
    payload = await management.get_all_existing_tokens_payload()
    assert [p["user_id"] for p in payload] == ["u1"]


async def test_tokens_payload_empty_on_validator_only_deployment(pg: FakeAccessControlPg, monkeypatch) -> None:
    # A validator-only chain has no mint-capable provider, so there are no api-keys to
    # enumerate: the payload is empty.
    registry._PROVIDERS._generation.committed()["validator"] = lambda _s: _ValidatorProvider()
    monkeypatch.setenv("ACCESS_CONTROL_AUTH_PROVIDERS", '["validator"]')
    reset_all_settings()
    try:
        assert await management.get_all_existing_tokens_payload() == []
    finally:
        reset_all_settings()


# -- orphaned policy rows (partial-restore state) ------------------------------


async def test_tokens_payload_flags_orphaned_minted_rows(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    # A live key (identity + minted policy), an orphan (minted policy, no identity),
    # and an account row (no fingerprint, no identity — never a key).
    await api_key_lifecycle.add_user_api_key("live", "live-desc", ["*"], owner_user_id=OWNER)
    pg.add_policy("orphan", scopes=["s"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-x"})
    pg.add_policy("account", scopes=["hooks"])

    by_id = {row["user_id"]: row for row in await management.get_all_existing_tokens_payload()}
    # A live key carries orphaned=False; the orphan is surfaced flagged and description-less
    # with its policy intact; the account row is not enumerated at all.
    assert by_id["live"]["orphaned"] is False
    assert by_id["orphan"]["orphaned"] is True
    assert by_id["orphan"]["description"] == ""
    assert by_id["orphan"]["scopes"] == ["s"]
    assert by_id["orphan"]["policy_data"] == {KEY_FINGERPRINT_CLAIM: "fp-x"}
    assert "account" not in by_id


async def test_api_key_state_reads_the_four_states(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    assert await management.api_key_state("nobody") == "absent"
    await api_key_lifecycle.add_user_api_key("live", "d", ["*"], owner_user_id=OWNER)
    assert await management.api_key_state("live") == "live"
    pg.add_policy("orphan", scopes=[], policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    assert await management.api_key_state("orphan") == "orphaned"
    pg.add_policy("account", scopes=["hooks"])
    assert await management.api_key_state("account") == "account"


async def test_null_fingerprint_value_is_an_account_row_not_a_minted_one(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    # A JSON null under the fingerprint claim is NOT a minted key: the marker is a
    # non-null value. The row is an account row — never listed as a token, and its state
    # is ``account``, not ``orphaned``.
    pg.add_policy("null-fp", scopes=["s"], policy_data={KEY_FINGERPRINT_CLAIM: None})
    assert [row["user_id"] for row in await management.get_all_existing_tokens_payload()] == []
    assert await management.api_key_state("null-fp") == "account"


# -- version bump --------------------------------------------------------------


async def test_bump_policy_version_increments(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    assert await policy_version.bump_policy_version() == 1
    assert await policy_version.bump_policy_version() == 2


async def test_bump_policy_version_with_the_gate_off_touches_no_redis(monkeypatch) -> None:
    # Nothing reads the policy version while access control is off, so the bump is a no-op:
    # it opens no Redis client (the real factory would raise with no URL configured).
    from tai42_kit.clients import client_ctx
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "false")
    monkeypatch.delenv("ACCESS_CONTROL_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    monkeypatch.setattr(policy_version, "client_ctx", client_ctx)
    reset_all_settings()
    assert await policy_version.bump_policy_version() is None


async def test_failed_version_bump_raises(pg: FakeAccessControlPg, provider: SpyApiKeyProvider, monkeypatch) -> None:
    fake = FakeRedis(strings={})

    async def _boom(*_a, **_k):
        raise RuntimeError("redis down")

    fake.incr = _boom  # type: ignore[method-assign]
    monkeypatch.setattr(policy_version, "client_ctx", make_client_ctx(fake))
    with pytest.raises(RuntimeError, match="redis down"):
        await policy_version.bump_policy_version()


# -- writers invalidate the policy cache ---------------------------------------


async def test_add_url_to_scope_bumps_once(pg: FakeAccessControlPg, bumps: list[int]) -> None:
    await management.add_url_to_scope("scope-a", "/a")
    assert bumps == [1]


async def test_remove_url_from_scope_bumps_once_when_it_existed(pg: FakeAccessControlPg, bumps: list[int]) -> None:
    await management.add_url_to_scope("scope-a", "/a")
    bumps.clear()
    existed, _ = await management.remove_url_from_scope("/a")
    assert existed is True
    assert bumps == [1]


async def test_remove_url_from_scope_does_not_bump_on_a_no_op(pg: FakeAccessControlPg, bumps: list[int]) -> None:
    existed, _ = await management.remove_url_from_scope("/never-mapped")
    assert existed is False
    assert bumps == []


async def test_remove_scope_bumps_once_when_something_was_deleted(pg: FakeAccessControlPg, bumps: list[int]) -> None:
    await management.add_url_to_scope("scope-a", "/a")
    bumps.clear()
    deleted, _ = await management.remove_scope("scope-a")
    assert deleted > 0
    assert bumps == [1]


async def test_remove_scope_does_not_bump_on_a_no_op(pg: FakeAccessControlPg, bumps: list[int]) -> None:
    deleted, _ = await management.remove_scope("scope-ghost")
    assert deleted == 0
    assert bumps == []


async def test_pin_route_public_bumps_once(pg: FakeAccessControlPg, bumps: list[int]) -> None:
    await management.pin_route_public("/open")
    assert bumps == [1]


async def test_pin_route_public_refused_does_not_bump(pg: FakeAccessControlPg, bumps: list[int]) -> None:
    reserved = S.reserved_public_pin_prefixes[0]
    with pytest.raises(ValueError, match="reserved"):
        await management.pin_route_public(f"{reserved}/x")
    assert bumps == []


async def test_unpin_public_route_bumps_only_when_it_was_pinned(pg: FakeAccessControlPg, bumps: list[int]) -> None:
    assert await management.unpin_public_route("/open") is False
    assert bumps == []
    await management.pin_route_public("/open")
    bumps.clear()
    assert await management.unpin_public_route("/open") is True
    assert bumps == [1]


async def test_restore_policy_body_bumps_only_when_restored(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, bumps: list[int]
) -> None:
    assert await management.restore_policy_body("ghost", {"scopes": [], "policy_data": {}, "condition": None}) is None
    assert bumps == []
    _, body, _ = await api_key_lifecycle.add_user_api_key("u1", "d", ["*"], owner_user_id=OWNER)
    bumps.clear()
    assert await management.restore_policy_body("u1", body) is not None
    assert bumps == [1]


async def test_policy_write_batch_bumps_once_for_many_writes(pg: FakeAccessControlPg, bumps: list[int]) -> None:
    async with policy_version.policy_write_batch():
        await management.add_url_to_scope("scope-a", "/a")
        await management.add_url_to_scope("scope-b", "/b")
        await management.pin_route_public("/open")
        assert bumps == []
    assert bumps == [1]


async def test_policy_write_batch_without_a_change_does_not_bump(pg: FakeAccessControlPg, bumps: list[int]) -> None:
    async with policy_version.policy_write_batch():
        await management.unpin_public_route("/never-pinned")
    assert bumps == []


async def test_policy_write_batch_bumps_when_the_body_raises(pg: FakeAccessControlPg, bumps: list[int]) -> None:
    async def _restore_that_raises() -> None:
        async with policy_version.policy_write_batch():
            await management.add_url_to_scope("scope-a", "/a")
            raise RuntimeError("mid-restore")

    with pytest.raises(RuntimeError, match="mid-restore"):
        await _restore_that_raises()
    # What was written before the raise is still invalidated.
    assert bumps == [1]


async def test_policy_write_batch_is_not_reentrant(pg: FakeAccessControlPg, bumps: list[int]) -> None:
    async with policy_version.policy_write_batch():
        with pytest.raises(RuntimeError, match="not reentrant"):
            async with policy_version.policy_write_batch():
                pass


async def test_writes_after_a_batch_bump_on_their_own(pg: FakeAccessControlPg, bumps: list[int]) -> None:
    async with policy_version.policy_write_batch():
        await management.add_url_to_scope("scope-a", "/a")
    await management.add_url_to_scope("scope-b", "/b")
    assert bumps == [1, 1]


# -- the stored template id a condition names ----------------------------------


async def test_create_principal_policy_refuses_a_condition_id_the_store_lacks(
    pg: FakeAccessControlPg, redis: FakeRedis, store_holding
) -> None:
    store_holding()
    with pytest.raises(ValueError, match=ACL_MATCH):
        await management.create_principal_policy("p1", [], None, {"id": "jq/acl"})
    assert pg.policy("p1") is None


async def test_restore_policy_body_refuses_a_condition_id_the_store_lacks(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, store_holding
) -> None:
    store_holding()
    await api_key_lifecycle.add_user_api_key("u1", "d", ["*"], owner_user_id=OWNER)
    body = {**pg.policy("u1"), "condition": {"id": "jq/acl"}}
    with pytest.raises(ValueError, match=ACL_MATCH):
        await management.restore_policy_body("u1", body)
    assert pg.policy("u1")["condition"] is None


# -- a principal's condition names only a stored file shared with everyone ------

_NOT_EVERYONE = "principal p1 names file jq/acl, which is not shared with everyone"


@pytest.fixture
def held_files(monkeypatch: pytest.MonkeyPatch) -> HeldStoredFiles:
    """The stored files' records over an empty content store, access control on.

    ``jq/acl`` is no stored file until a test records it.
    """
    files = install_held_stored_files(monkeypatch, MappedStorage({}))
    set_ownership_gate(monkeypatch, enable=True)
    return files


def _record_acl(storage_records: HeldStoredFiles, shared_with: list[str] | str | None) -> None:
    """Record ``jq/acl`` as its maker ``x``'s file, private (``None``) or shared with ``shared_with``."""
    if shared_with is None:
        storage_records.own("jq/acl", "x")
    else:
        storage_records.own("jq/acl", "x", visibility="shared", shared_with=shared_with)


@pytest.mark.parametrize("shared_with", [None, ["alice"]])
async def test_create_principal_policy_refuses_a_file_not_shared_with_everyone_until_shared(
    pg: FakeAccessControlPg, redis: FakeRedis, held_files: HeldStoredFiles, shared_with: list[str] | None
) -> None:
    records = held_files
    _record_acl(records, shared_with)
    with pytest.raises(ValueError, match="^" + re.escape(_NOT_EVERYONE) + "$"):
        await management.create_principal_policy("p1", [], None, {"id": "jq/acl"})
    assert pg.policy("p1") is None

    _record_acl(records, "*")
    await management.create_principal_policy("p1", [], None, {"id": "jq/acl"})
    assert pg.policy("p1")["condition"] == {"id": "jq/acl"}
    assert records.records["jq/acl"].owner == "x"


@pytest.mark.parametrize("shared_with", [None, ["alice"]])
async def test_restore_policy_body_of_a_principal_refuses_a_file_not_shared_with_everyone_until_shared(
    pg: FakeAccessControlPg, redis: FakeRedis, held_files: HeldStoredFiles, shared_with: list[str] | None
) -> None:
    records = held_files
    pg.add_principal("p1")
    await management.create_principal_policy("p1", [], None, None)
    _record_acl(records, shared_with)
    body = {**pg.policy_body("p1"), "condition": {"id": "jq/acl"}}
    with pytest.raises(ValueError, match="^" + re.escape(_NOT_EVERYONE) + "$"):
        await management.restore_policy_body("p1", body)
    assert pg.policy("p1")["condition"] is None

    _record_acl(records, "*")
    assert await management.restore_policy_body("p1", body) is not None
    assert pg.policy("p1")["condition"] == {"id": "jq/acl"}


@pytest.mark.parametrize("shared_with", [None, ["alice"]])
async def test_edit_of_a_principal_policy_refuses_a_file_not_shared_with_everyone_until_shared(
    pg: FakeAccessControlPg, redis: FakeRedis, held_files: HeldStoredFiles, shared_with: list[str] | None
) -> None:
    records = held_files
    pg.add_principal("p1")
    await management.create_principal_policy("p1", [], None, None)
    before = pg.policy_body("p1")
    _record_acl(records, shared_with)
    with pytest.raises(ValueError, match="^" + re.escape(_NOT_EVERYONE) + "$"):
        await api_key_lifecycle.edit_user_payload("p1", condition=TemplatedText(id="jq/acl"))
    assert pg.policy_body("p1") == before

    _record_acl(records, "*")
    committed = await api_key_lifecycle.edit_user_payload("p1", condition=TemplatedText(id="jq/acl"))
    assert committed is not None
    assert committed["condition"] == {"id": "jq/acl"}
    assert pg.policy("p1")["condition"] == {"id": "jq/acl"}


async def test_an_administrator_s_edit_of_a_principal_policy_naming_another_maker_s_file_gets_the_one_text(
    monkeypatch: pytest.MonkeyPatch, pg: FakeAccessControlPg, redis: FakeRedis
) -> None:
    pg.add_principal("p1")
    await management.create_principal_policy("p1", [], None, None)
    before = pg.policy_body("p1")
    stage_another_makers_private_file(monkeypatch, "jq/acl", maker="x")
    records = ownership_module.stored_file_ownership()
    assert isinstance(records, MemoryStoredFileOwnership)

    with bound_caller_identity("root", is_admin=True):
        with pytest.raises(ValueError, match="^" + re.escape(_NOT_EVERYONE) + "$"):
            await api_key_lifecycle.edit_user_payload("p1", condition=TemplatedText(id="jq/acl"))
        assert pg.policy_body("p1") == before

        records.own("jq/acl", "x", visibility="shared", shared_with="*")
        committed = await api_key_lifecycle.edit_user_payload("p1", condition=TemplatedText(id="jq/acl"))

    assert committed is not None
    assert committed["condition"] == {"id": "jq/acl"}
    assert records.records["jq/acl"].owner == "x"


async def test_restore_policy_body_of_a_key_may_name_a_private_file(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, held_files: HeldStoredFiles
) -> None:
    _record_acl(held_files, None)
    await api_key_lifecycle.add_user_api_key("u1", "d", ["*"], owner_user_id=OWNER)
    body = {**pg.policy_body("u1"), "condition": {"id": "jq/acl"}}
    assert await management.restore_policy_body("u1", body) is not None
    assert pg.policy("u1")["condition"] == {"id": "jq/acl"}


# -- a principal's policy write raced by a lowering of the file it names ------------------------

_UNSHARE_REFUSED = "file jq/acl cannot be unshared — held by:"


@pytest.fixture
def lowering(
    monkeypatch: pytest.MonkeyPatch, pg: FakeAccessControlPg, redis: FakeRedis, held_files: HeldStoredFiles
) -> Iterator[HeldStoredFiles]:
    """``p1`` provisioned with a policy naming no file, ``jq/acl`` shared with everyone, the lowering's reads faked."""
    with lowering_reads_the_configurations(monkeypatch):
        yield held_files


async def _provisioned() -> None:
    await management.create_principal_policy("p1", [], None, None)


async def _create(pg: FakeAccessControlPg) -> Any:
    return await management.create_principal_policy("p1", [], None, {"id": "jq/acl"})


async def _restore(pg: FakeAccessControlPg) -> Any:
    pg.add_principal("p1")
    await _provisioned()
    return await management.restore_policy_body("p1", {**pg.policy_body("p1"), "condition": {"id": "jq/acl"}})


async def _edit(pg: FakeAccessControlPg) -> Any:
    pg.add_principal("p1")
    await _provisioned()
    return await api_key_lifecycle.edit_user_payload("p1", condition=TemplatedText(id="jq/acl"))


#: Each principal door, and the store write it lands inside the hold.
_PRINCIPAL_DOORS = pytest.mark.parametrize(
    ("door", "owner", "write"),
    [
        (_create, lambda: type(access_control_store()), "create_policy"),
        (_restore, lambda: _PrincipalGuard, "restore_policy_body"),
        (_edit, lambda: _PrincipalGuard, "update_policy_fields"),
    ],
    ids=["create", "restore", "edit"],
)


def _pause_at(monkeypatch: pytest.MonkeyPatch, owner: type, write: str, pg: FakeAccessControlPg) -> Pause:
    """Pause ``owner``'s ``write`` once it is called for a policy naming ``jq/acl``."""
    pause = Pause()
    original = getattr(owner, write)

    async def paused(self: Any, *args: Any, **kwargs: Any) -> Any:
        if "jq/acl" in repr((args, kwargs)):
            await pause()
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(owner, write, paused)
    return pause


@_PRINCIPAL_DOORS
async def test_a_lowering_raced_against_a_principal_policy_write_waits_for_it_and_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    pg: FakeAccessControlPg,
    lowering: HeldStoredFiles,
    door: Callable[[FakeAccessControlPg], Awaitable[Any]],
    owner: Callable[[], type],
    write: str,
) -> None:
    _record_acl(lowering, "*")
    pause = _pause_at(monkeypatch, owner(), write, pg)

    race = await race_lowering(door(pg), pause, lambda: lower_to_private("jq/acl"))

    assert race.lowering_waited
    assert isinstance(race.lowered, ConflictError)
    assert str(race.lowered).startswith(_UNSHARE_REFUSED)
    assert pg.policy("p1")["condition"] == {"id": "jq/acl"}
    assert lowering.records["jq/acl"].shared_with == "*"


@_PRINCIPAL_DOORS
async def test_a_principal_policy_write_after_the_lowering_landed_is_refused(
    pg: FakeAccessControlPg,
    lowering: HeldStoredFiles,
    door: Callable[[FakeAccessControlPg], Awaitable[Any]],
    owner: Callable[[], type],
    write: str,
) -> None:
    _record_acl(lowering, "*")
    await lower_to_private("jq/acl")

    with pytest.raises(ValueError, match="^" + re.escape(_NOT_EVERYONE) + "$"):
        await door(pg)

    policy = pg.policy("p1")
    assert policy is None or policy["condition"] is None


@_PRINCIPAL_DOORS
async def test_a_principal_policy_write_that_raises_lands_nothing_and_releases_the_file(
    monkeypatch: pytest.MonkeyPatch,
    pg: FakeAccessControlPg,
    lowering: HeldStoredFiles,
    door: Callable[[FakeAccessControlPg], Awaitable[Any]],
    owner: Callable[[], type],
    write: str,
) -> None:
    _record_acl(lowering, "*")
    original = getattr(owner(), write)

    async def refuse(self: Any, *args: Any, **kwargs: Any) -> Any:
        if "jq/acl" in repr((args, kwargs)):
            raise ConnectionError("the policy store is down")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(owner(), write, refuse)

    with pytest.raises(ConnectionError, match="is down"):
        await door(pg)

    policy = pg.policy("p1")
    assert policy is None or policy["condition"] is None
    await asyncio.wait_for(lower_to_private("jq/acl"), 5)
    assert lowering.records["jq/acl"].shared_with is None
