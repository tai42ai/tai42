"""The publication as an owned kind: its registration, its sharing, its moves to another owner and its counts."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from functools import partial

import pytest
from tai42_contract.ownership import (
    ExistenceQuery,
    OwnedKindRegistration,
    OwnerRewrite,
    OwnershipAct,
    RecordDisabledError,
    RecordOutOfReachError,
)
from tai42_contract.publications import PUBLICATION_KIND, PublicationOwnership
from tai42_contract.versioning.errors import DocumentNotFoundError

from tai42_skeleton.operations.errors import BadRequestError, ConflictError
from tai42_skeleton.operations.limits.usage import usage_of
from tai42_skeleton.operations.publications.ownership_acts import (
    rename_publication,
    share_publication,
    unshare_publication,
)
from tai42_skeleton.publications import ownership as ownership_module
from tai42_skeleton.publications.ownership import (
    publication_registration,
    rewrite_publication_ownership,
)
from tai42_skeleton.publications.reach import reached_publication
from tai42_skeleton.publications.store import publication_store

from ._owned_world import OwnedWorld, acting, owned_world

_KEYED = {"runs_as": "key-1", "runs_as_fingerprint": "fp-1"}


@pytest.fixture
def world(
    monkeypatch: pytest.MonkeyPatch, publications_pg: object, ledger_redis: object, open_reach: None
) -> Iterator[OwnedWorld]:
    with owned_world(monkeypatch) as made:
        yield made


async def _moved_to_admin(registration: OwnedKindRegistration, name: str) -> None:
    [(_, record)] = await registration.records_named([name])
    move = OwnerRewrite(name=name, owner="admin", transferred_by="admin", transferred_at=datetime.now(UTC))
    await registration.rewrite_owner(move, record)


def test_the_kind_is_a_team_thing_with_its_share_route() -> None:
    registration = publication_registration()
    assert registration.kind is PUBLICATION_KIND
    assert registration.share_route == "/api/publications/{name}/share"
    assert registration.write_sharing is not None
    assert registration.remove_with_owner is not None


async def test_the_registration_lists_a_person_s_publications_and_tells_an_administrator_they_exist(
    world: OwnedWorld,
) -> None:
    await world.made("docs")
    await world.made("tracker", "app")
    await world.made("notes", owner="bob")
    registration = publication_registration()

    assert [row.name for row in await registration.list_by_owner("alice")] == ["docs", "tracker"]
    query = ExistenceQuery(caller="admin", owners=None, after_name=None, limit=10)
    assert [(row.name, row.owner) for row in await registration.list_for_existence(query)] == [
        ("docs", "alice"),
        ("notes", "bob"),
        ("tracker", "alice"),
    ]


async def test_a_share_grants_the_read_and_no_act_of_the_owner(world: OwnedWorld) -> None:
    await world.made("docs")
    read = partial(reached_publication, "docs", OwnershipAct.READ)
    with pytest.raises(RecordOutOfReachError):
        await acting("bob", read)

    shared = await acting("alice", lambda: share_publication("docs", ["bob"]))

    assert (shared.name, shared.visibility, shared.shared_with) == ("docs", "shared", ["bob"])
    assert (await acting("bob", read)).name == "docs"
    for act in (
        lambda: rename_publication("docs", "mine"),
        lambda: share_publication("docs", "*"),
        lambda: unshare_publication("docs"),
    ):
        with pytest.raises(RecordOutOfReachError):
            await acting("bob", act)

    unshared = await acting("alice", lambda: unshare_publication("docs"))
    assert (unshared.visibility, unshared.shared_with) == ("private", None)
    with pytest.raises(RecordOutOfReachError):
        await acting("bob", read)


async def test_a_disabled_publication_is_read_by_its_owner_and_no_sharee(world: OwnedWorld) -> None:
    await world.made("docs", visibility="shared", shared_with=["bob"], enabled=False)
    read = partial(reached_publication, "docs", OwnershipAct.READ)
    assert (await acting("alice", read)).name == "docs"
    with pytest.raises(RecordDisabledError):
        await acting("bob", read)


async def test_a_move_to_an_administrator_empties_what_the_tools_run_as_and_keeps_the_rest(world: OwnedWorld) -> None:
    record = await world.made("docs", **_KEYED)

    await _moved_to_admin(publication_registration(), "docs")

    moved = await publication_store().get("docs")
    assert (moved.ownership.owner, moved.ownership.transferred_by) == ("admin", "admin")
    assert (moved.ownership.runs_as, moved.ownership.runs_as_fingerprint) == (None, None)
    assert moved.live == record.live
    assert len(world.storage.items) == 1


async def test_a_rename_keeps_the_publication_and_moves_its_address(world: OwnedWorld) -> None:
    record = await world.made("docs", **_KEYED)

    renamed = await acting("alice", lambda: rename_publication("docs", "manual"))

    assert (renamed.name, renamed.address) == ("manual", "https://manual.platform.example")
    assert (renamed.settings.tools, renamed.runs_as) == (["echo"], "key-1")
    assert (await publication_store().get("manual")).document_id == record.document_id
    with pytest.raises(DocumentNotFoundError):
        await publication_store().get("docs")


async def test_a_rename_leaves_an_app_s_sandbox_as_it_is(world: OwnedWorld) -> None:
    key = await world.brought_up(await world.made("tracker", "app"))
    await acting("alice", lambda: rename_publication("tracker", "board"))
    assert await world.sandboxes() == {key: "running"}


async def test_a_rename_to_a_held_name_or_to_none_a_publication_may_take_is_refused(world: OwnedWorld) -> None:
    await world.made("docs")
    await world.made("notes", owner="bob")
    with pytest.raises(ConflictError, match=r"^a publication named notes exists$") as held:
        await acting("alice", lambda: rename_publication("docs", "notes"))
    with pytest.raises(BadRequestError, match="a name is lower-case letters") as broken:
        await acting("alice", lambda: rename_publication("docs", "My--Docs"))
    assert held.value.extra == broken.value.extra == {"field": "new_name"}
    assert (await publication_store().get("docs")).ownership.owner == "alice"


async def test_an_act_on_a_name_no_publication_holds_is_out_of_reach(world: OwnedWorld) -> None:
    for act in (
        lambda: rename_publication("gone", "docs"),
        lambda: share_publication("gone", "*"),
        lambda: rewrite_publication_ownership("gone", PublicationOwnership(owner="alice")),
    ):
        with pytest.raises(RecordOutOfReachError, match=r"^publication gone is not yours or does not exist$"):
            await acting("alice", act)


async def test_the_two_counts_count_every_kind_and_the_apps_alone(world: OwnedWorld) -> None:
    await world.made("docs")
    await world.made("tracker", "app")
    await world.made("notes", owner="bob")
    assert await usage_of("max_publications", ["alice"]) == 2
    assert await usage_of("max_apps", ["alice"]) == 1

    await _moved_to_admin(publication_registration(), "tracker")
    assert await usage_of("max_publications", ["alice"]) == 1
    assert await usage_of("max_apps", ["admin"]) == 1


async def test_with_no_skeleton_database_nobody_owns_a_publication(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ownership_module, "component_store_configured", lambda _component: False)
    assert await usage_of("max_publications", ["alice"]) == 0
    assert await usage_of("max_apps", ["alice"]) == 0
