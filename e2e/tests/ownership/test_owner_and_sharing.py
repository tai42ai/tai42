"""Every owned kind is owned by the principal that acted, private until its owner shares it.

Over ``access_controlled_doors_stack`` (access control on), on each core owned kind of the set's table,
driven through its own routes by accounts of the role its create serves, each acting through a key of its
own or signed in:

- a create is owned by the key's principal, never the key: the account's other key reaches it;
- a create whose body names an owner is refused;
- a record is private until shared: no other principal's list returns it, and an act on it that
  is the owner's is refused ``404 <kind> <name> is not yours or does not exist``;
- a share with a named principal puts it in the other's list, and the unshare takes it out again;
- a share with ``*`` is its owner's signed in, in every other's list until the unshare; through the
  owner's own key, and signed in while an administrator's switch keeps them from it, it is refused, the
  record as private as it was.

The share of an agent template, a variable and a member's sandbox profile, and a connector's create naming
whom it is shared with, take the same two refusals; a key shares with the principals it names.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

from tai42_e2e.principals import display_name_of
from tai42_e2e.seeded_records import seed_sandbox_profile, seed_variable
from tai42_e2e.session_setup import template
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import out_of_reach

from ._ownership_support import (
    CONNECTORS,
    OWNED_KINDS,
    OwnedKindDoors,
    SignedInPerson,
    as_key,
    create_owned,
    make_owned,
    seed_principal,
    seed_second_key,
    sign_in_person,
    slug,
)

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:backend",
    "setting:seeded-access-control",
    "store:redis",
    "setting:conversations:redis",
    "setting:extension:schedule_task",
)

_BY_A_KEY = {"error": "sharing with everyone is done signed in, not with a key"}


@asynccontextmanager
async def _kept_from_everyone(stack: TaiStack, principal: str) -> AsyncIterator[dict[str, str]]:
    """``principal`` kept, by their settings, from sharing with everyone inside the block: the refusal they read."""
    root = stack.api()
    await root.put(f"/api/limits/{principal}", json={"share_with_everyone": False})
    try:
        yield {"error": f"{await display_name_of(root, principal)} may not share with everyone"}
    finally:
        await root.put(f"/api/limits/{principal}", json={"share_with_everyone": None})


_KINDS = pytest.mark.parametrize("kind", list(OWNED_KINDS.values()), ids=list(OWNED_KINDS))


@_KINDS
async def test_a_create_is_owned_by_the_principal_its_key_acts_as(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], kind: OwnedKindDoors
) -> None:
    stack = access_controlled_doors_stack
    maker = seed_principal(stack, uniq, role=kind.maker_role)
    name = await make_owned(stack, kind, maker, slug(uniq, "owned"))

    # The account's other key reaches the record: the act was the account's, not the key's.
    listed = await kind.listed(as_key(stack, seed_second_key(stack, maker, uniq)))
    assert name in listed, listed
    row = listed[name]
    assert row["owner"] == maker.owner_id, row
    assert (row["visibility"], row["shared_with"]) == ("private", None), row


@_KINDS
async def test_a_create_naming_an_owner_is_refused(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], kind: OwnedKindDoors
) -> None:
    stack = access_controlled_doors_stack
    maker, other = seed_principal(stack, uniq, role=kind.maker_role), seed_principal(stack, uniq)
    readers = [as_key(stack, maker), as_key(stack, other)]
    before = [set(await kind.listed(reader)) for reader in readers]

    await create_owned(stack, kind, maker, slug(uniq, "claimed"), extra={"owner": other.owner_id}, expect=400)

    assert [set(await kind.listed(reader)) for reader in readers] == before


@_KINDS
async def test_a_record_is_private_until_its_owner_shares_it(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], kind: OwnedKindDoors
) -> None:
    stack = access_controlled_doors_stack
    maker, other = seed_principal(stack, uniq, role=kind.maker_role), seed_principal(stack, uniq)
    name = await make_owned(stack, kind, maker, slug(uniq, "private"))
    maker_api, other_api = as_key(stack, maker), as_key(stack, other)

    assert name not in await kind.listed(other_api)
    # The share is the owner's act: to anyone else the record is not there.
    refusal = await kind.share(other_api, name, [other.owner_id], expect=404)
    assert refusal["error"] == out_of_reach(kind.noun, name), refusal

    shared = await kind.share(maker_api, name, [other.owner_id])
    assert (shared["visibility"], shared["shared_with"]) == ("shared", [other.owner_id]), shared
    assert name in await kind.listed(other_api)

    unshared = await kind.unshare(maker_api, name)
    assert (unshared["visibility"], unshared["shared_with"]) == ("private", None), unshared
    assert name not in await kind.listed(other_api)


@pytest.mark.needs("kind:accounts")
@_KINDS
async def test_a_record_is_made_everyone_s_by_its_owner_signed_in_and_never_by_a_key(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], kind: OwnedKindDoors
) -> None:
    stack = access_controlled_doors_stack
    maker = await sign_in_person(stack, uniq, role=kind.maker_role)
    other_api = as_key(stack, seed_principal(stack, uniq))
    name = await kind.make(maker.account, slug(uniq, "everyone"), runs_as=maker.key_id if kind.fires_later else None)

    assert await kind.share(maker.key, name, "*", expect=403) == _BY_A_KEY
    async with _kept_from_everyone(stack, maker.principal) as refusal:
        assert await kind.share(maker.account, name, "*", expect=403) == refusal
    row = (await kind.listed(maker.account))[name]
    assert (row["visibility"], row["shared_with"]) == ("private", None), row
    assert name not in await kind.listed(other_api)

    everyone = await kind.share(maker.account, name, "*")
    assert (everyone["visibility"], everyone["shared_with"]) == ("shared", "*"), everyone
    assert name in await kind.listed(other_api)

    unshared = await kind.unshare(maker.account, name)
    assert (unshared["visibility"], unshared["shared_with"]) == ("private", None), unshared
    assert name not in await kind.listed(other_api)


async def _shared_under_the_rule(
    stack: TaiStack, uniq: Callable[[str], str], maker: SignedInPerson, resource: str, name: str
) -> None:
    """``maker`` shares the record ``name`` at its ``resource``: with everyone signed in alone, and only while no
    switch keeps them from it, and with a principal it names through its key."""
    other = seed_principal(stack, uniq)
    share, unshare = f"{resource}/share", f"{resource}/unshare"

    assert await maker.key.post(share, json={"with": "*"}, expect=403) == _BY_A_KEY
    async with _kept_from_everyone(stack, maker.principal) as refusal:
        assert await maker.account.post(share, json={"with": "*"}, expect=403) == refusal

    assert await maker.key.post(share, json={"with": [other.owner_id]}) == {
        "name": name,
        "visibility": "shared",
        "shared_with": [other.owner_id],
    }
    everyone = {"name": name, "visibility": "shared", "shared_with": "*"}
    assert await maker.account.post(share, json={"with": "*"}) == everyone
    private = {"name": name, "visibility": "private", "shared_with": None}
    assert await maker.account.post(unshare) == private


@pytest.mark.needs("kind:accounts")
@pytest.mark.parametrize("kind", ["variable", "sandbox-profile"])
async def test_a_variable_and_a_sandbox_profile_are_shared_under_the_same_rule(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], kind: str
) -> None:
    stack = access_controlled_doors_stack
    maker = await sign_in_person(stack, uniq, role="editor")
    name = uniq("shared").upper()
    if kind == "variable":
        seed_variable(stack, name, "a value", owner=maker.principal)
        await _shared_under_the_rule(stack, uniq, maker, f"/api/variables/{name}", name)
    else:
        seed_sandbox_profile(stack, name, owner=maker.principal, idle_seconds=600)
        await _shared_under_the_rule(stack, uniq, maker, f"/api/sandbox/profiles/{name}", name)


@pytest.mark.needs("kind:accounts", "setting:agent-kind:e2e-fake-kind")
async def test_an_agent_is_shared_under_the_same_rule(ownership_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    maker = await sign_in_person(ownership_stack, uniq, role="editor")
    agent = await template(maker.account, uniq)
    await _shared_under_the_rule(ownership_stack, uniq, maker, f"/api/agents/{agent}", agent)


@pytest.mark.needs("kind:accounts")
async def test_a_connector_s_create_shares_it_under_the_same_rule(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    maker, other = await sign_in_person(stack, uniq, role="editor"), seed_principal(stack, uniq)
    everyone: dict[str, Any] = {"with": "*"}
    before = set(await CONNECTORS.listed(maker.account))

    assert await CONNECTORS.create(maker.key, slug(uniq, "by-key"), None, everyone, 403) == _BY_A_KEY
    async with _kept_from_everyone(stack, maker.principal) as refusal:
        assert await CONNECTORS.create(maker.account, slug(uniq, "kept"), None, everyone, 403) == refusal
    assert set(await CONNECTORS.listed(maker.account)) == before

    named = await CONNECTORS.create(maker.key, slug(uniq, "named"), None, {"with": [other.owner_id]}, 200)
    assert named["source"]["shared_with"] == [other.owner_id], named
    shared = await CONNECTORS.create(maker.account, slug(uniq, "shared"), None, everyone, 200)
    assert shared["source"]["shared_with"] == "*", shared
    assert {named["id"], shared["id"]} <= set(await CONNECTORS.listed(as_key(stack, other)))
