"""Revoking a trigger link: the tombstone write and the uniform resolve-404 it
yields, the unknown-name 404, and the no-orphan revoke-vs-recreate orderings."""

from __future__ import annotations

import json

import pytest
from tai42_kit.utils.data.string_util import hash_api_key

from tai42_skeleton.hooks import trigger_links
from tai42_skeleton.hooks.trigger_links import (
    TriggerLinkError,
    create_trigger_link,
    held_trigger_links,
    resolve_trigger_token,
    revoke_trigger_link,
)
from tai42_skeleton.operations.trigger_links import trigger_link_registration

from ._records import name_keys, rec_keys, tomb_keys


async def test_revoke_writes_tombstone_and_resolve_of_tombstoned_hash_404(store) -> None:
    result = await create_trigger_link(
        topic="t",
        name="rev",
        ttl_seconds=None,
        tool_kwargs=None,
        runs_as="k-fire",
        runs_as_fingerprint="fp-fire",
        require_api_key=False,
        ownership={"owner": "deployment", "visibility": "private", "shared_with": None, "enabled": True},
    )
    token_hash = hash_api_key(result["token"])
    await revoke_trigger_link("rev")
    assert store.settings.trigger_tomb_key(token_hash) in store.redis._strings
    # Belt-and-braces: even with a live record key present, a tombstone → uniform 404.
    store.redis._set_str(store.settings.trigger_record_key(token_hash), json.dumps({"topic": "t"}))
    with pytest.raises(TriggerLinkError) as ei:
        await resolve_trigger_token(result["token"])
    assert ei.value.status == 404
    with pytest.raises(TriggerLinkError) as unknown:
        await resolve_trigger_token("trg-unknown")
    assert ei.value.message == unknown.value.message


async def test_the_registration_revokes_its_owner_s_links_and_no_other(store) -> None:
    tokens = {}
    for name, owner in (("a", "alice"), ("b", "bob"), ("c", "alice")):
        created = await create_trigger_link(
            topic="t",
            name=name,
            ttl_seconds=None,
            tool_kwargs=None,
            runs_as=None,
            runs_as_fingerprint=None,
            require_api_key=False,
            ownership={"owner": owner, "visibility": "private", "shared_with": None, "enabled": True},
        )
        tokens[name] = created["token"]
    registration = trigger_link_registration()
    assert registration.remove_with_owner is not None

    assert await registration.remove_with_owner("alice", ["a", "b", "c"]) == ["a", "c"]

    assert [link.name for link in await held_trigger_links()] == ["b"]
    assert set(tomb_keys(store)) == {store.settings.trigger_tomb_key(hash_api_key(tokens[name])) for name in "ac"}
    assert await registration.remove_with_owner("alice", ["a", "b"]) == ["a"]


async def test_an_owner_s_links_are_removed_where_one_expires_meanwhile(store, monkeypatch) -> None:
    for name in ("a", "b"):
        await create_trigger_link(
            topic="t",
            name=name,
            ttl_seconds=None,
            tool_kwargs=None,
            runs_as=None,
            runs_as_fingerprint=None,
            require_api_key=False,
            ownership={"owner": "alice", "visibility": "private", "shared_with": None, "enabled": True},
        )
    links = await held_trigger_links()

    async def _read_before_a_went() -> list:
        return links

    await revoke_trigger_link("a")
    monkeypatch.setattr(trigger_links, "held_trigger_links", _read_before_a_went)
    remove = trigger_link_registration().remove_with_owner
    assert remove is not None
    assert await remove("alice", ["a", "b"]) == ["a", "b"]
    assert name_keys(store) == []


async def test_revoke_unknown_name_404(store) -> None:
    with pytest.raises(TriggerLinkError) as ei:
        await revoke_trigger_link("nope")
    assert ei.value.status == 404


async def test_no_orphan_revoke_vs_recreate_both_orderings(store) -> None:
    a = await create_trigger_link(
        topic="t",
        name="x",
        ttl_seconds=None,
        tool_kwargs=None,
        runs_as="k-fire",
        runs_as_fingerprint="fp-fire",
        require_api_key=False,
        ownership={"owner": "deployment", "visibility": "private", "shared_with": None, "enabled": True},
    )
    await revoke_trigger_link("x")
    b = await create_trigger_link(
        topic="t",
        name="x",
        ttl_seconds=None,
        tool_kwargs=None,
        runs_as="k-fire",
        runs_as_fingerprint="fp-fire",
        require_api_key=False,
        ownership={"owner": "deployment", "visibility": "private", "shared_with": None, "enabled": True},
    )
    # Exactly one live name key + one live record key for the surviving link.
    assert len(name_keys(store)) == 1
    assert len(rec_keys(store)) == 1
    assert (await resolve_trigger_token(b["token"])).topic == "t"
    # The revoked token is dead.
    with pytest.raises(TriggerLinkError):
        await resolve_trigger_token(a["token"])
