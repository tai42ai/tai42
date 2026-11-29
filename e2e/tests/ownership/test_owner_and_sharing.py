"""Every owned kind is owned by the principal that acted, private until its owner shares it.

Over ``access_controlled_doors_stack`` (access control on), on each core owned kind — the
schedule, the hook, the trigger link, the conversation route, the preset and the stored file —
driven through its own routes by editor accounts, each acting through a key of its own:

- a create is owned by the key's principal, never the key: the account's other key reaches it;
- a create whose body names an owner is refused; the stored file's upload, which reads its own
  fields alone, stores the file as the uploader's;
- a record is private until shared: no other principal's list returns it, and an act on it that
  is the owner's is refused ``404 <kind> <name> is not yours or does not exist``;
- a share with a named principal and a share with ``*`` each put it in the other's list, and the
  unshare takes it out again.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.stack import TaiStack

from ._ownership_support import (
    FILES,
    OWNED_KINDS,
    OwnedKindDoors,
    as_key,
    create_owned,
    out_of_reach,
    seed_principal,
    seed_second_key,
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

_KINDS = pytest.mark.parametrize("kind", list(OWNED_KINDS.values()), ids=list(OWNED_KINDS))

_WHOLE_BODY_KINDS = {kind_id: kind for kind_id, kind in OWNED_KINDS.items() if kind.reads_whole_body}


@_KINDS
async def test_a_create_is_owned_by_the_principal_its_key_acts_as(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], kind: OwnedKindDoors
) -> None:
    stack = access_controlled_doors_stack
    maker = seed_principal(stack, uniq)
    name = slug(uniq, "owned")
    await create_owned(stack, kind, maker, name)

    # The account's other key reaches the record: the act was the account's, not the key's.
    listed = await kind.listed(as_key(stack, seed_second_key(stack, maker, uniq)))
    assert name in listed, listed
    row = listed[name]
    assert row["owner"] == maker.owner_id, row
    assert (row["visibility"], row["shared_with"]) == ("private", None), row


@pytest.mark.parametrize("kind", list(_WHOLE_BODY_KINDS.values()), ids=list(_WHOLE_BODY_KINDS))
async def test_a_create_naming_an_owner_is_refused(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], kind: OwnedKindDoors
) -> None:
    stack = access_controlled_doors_stack
    maker, other = seed_principal(stack, uniq), seed_principal(stack, uniq)
    name = slug(uniq, "claimed")

    await create_owned(stack, kind, maker, name, extra={"owner": other.owner_id}, expect=400)

    assert name not in await kind.listed(as_key(stack, maker))
    assert name not in await kind.listed(as_key(stack, other))


async def test_an_upload_naming_an_owner_stores_the_uploaders_file(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    maker, other = seed_principal(stack, uniq), seed_principal(stack, uniq)
    name = slug(uniq, "claimed-file")

    await create_owned(stack, FILES, maker, name, extra={"owner": other.owner_id})

    assert name in await FILES.listed(as_key(stack, maker))
    assert name not in await FILES.listed(as_key(stack, other))


@_KINDS
async def test_a_record_is_private_until_its_owner_shares_it(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], kind: OwnedKindDoors
) -> None:
    stack = access_controlled_doors_stack
    maker, other = seed_principal(stack, uniq), seed_principal(stack, uniq)
    name = slug(uniq, "private")
    await create_owned(stack, kind, maker, name)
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

    everyone = await kind.share(maker_api, name, "*")
    assert (everyone["visibility"], everyone["shared_with"]) == ("shared", "*"), everyone
    assert name in await kind.listed(other_api)
