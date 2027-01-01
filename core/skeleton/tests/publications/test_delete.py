"""The end of a publication: its record, its settings, its files and its sandboxes, by its owner or with its account."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import get_args

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.publications import PublicationOwnership, PublicationSettings, PublishedFiles, UploadSource
from tai42_contract.sandbox import SandboxUnavailableError

from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.limits.usage import usage_of
from tai42_skeleton.operations.publications.ownership_acts import PublicationDeleted, delete_publication
from tai42_skeleton.publications.app_rows import Lane
from tai42_skeleton.publications.bodies import content_body, empty_body
from tai42_skeleton.publications.ownership import publication_registration
from tai42_skeleton.publications.settings_store import publication_settings_store
from tai42_skeleton.publications.store import publication_store
from tai42_skeleton.template.errors import NoStorageProviderError

from ._owned_world import OwnedWorld, acting, owned_world


@pytest.fixture
def world(
    monkeypatch: pytest.MonkeyPatch, publications_pg: object, ledger_redis: object, open_reach: None
) -> Iterator[OwnedWorld]:
    with owned_world(monkeypatch) as made:
        yield made


async def _delete(name: str, principal: str = "alice") -> PublicationDeleted:
    return await acting(principal, lambda: delete_publication(name))


async def _names() -> list[str]:
    return [record.name for record in await publication_store().list()]


async def test_a_delete_removes_the_record_its_settings_and_every_object_and_no_other_s(world: OwnedWorld) -> None:
    await world.made("notes", owner="bob")
    kept = dict(world.storage.items)
    await world.made("docs")
    await world.published_again("docs")
    assert len(world.storage.items) == 3

    deleted = await _delete("docs")

    assert deleted.model_dump() == {"name": "docs"}
    assert await _names() == ["notes"]
    assert list(await publication_settings_store().all()) == ["notes"]
    assert world.storage.items == kept
    assert await usage_of("max_publications", ["alice"]) == 0


async def test_a_delete_removes_the_objects_under_every_store_the_versions_name(world: OwnedWorld) -> None:
    await world.made("docs")
    joined = content_body(empty_body("files"), files=PublishedFiles(count=1, bytes=5), source=UploadSource())
    await publication_store().publish("docs", joined, live=False)
    world.storage.put(f"publications/{joined.store}/{joined.preview}/a/b.txt", b"hello")
    # An object a cut publish left: no version names its preview.
    world.storage.put(f"publications/{joined.store}/00000000/c.txt", b"hello")

    await _delete("docs")

    assert world.storage.items == {}


async def test_a_delete_of_an_app_ends_both_sandboxes_with_their_disks(world: OwnedWorld) -> None:
    app = await world.made("tracker", "app")
    await world.brought_up(app)
    await world.brought_up(app, "test")
    other = await world.brought_up(await world.made("board", "app"))

    await _delete("tracker")

    assert await world.sandboxes() == {other: "running"}
    assert set(world.sandbox.disks) == set(world.sandbox.homes) == {other}
    assert await _names() == ["board"]


@pytest.mark.parametrize("held", get_args(Lane))
async def test_an_app_being_brought_up_is_not_deleted_and_nothing_of_it_is_touched(
    world: OwnedWorld, held: Lane
) -> None:
    app = await world.made("tracker", "app")
    key = await world.brought_up(app)
    hold = await world.rows.take_hold(app.document_id, held)
    assert hold is not None

    with pytest.raises(ConflictError, match=f"^the {held} app of publication 'tracker' is being brought up for a vis"):
        await _delete("tracker")

    assert await _names() == ["tracker"]
    assert len(world.storage.items) == 1
    assert await world.sandboxes() == {key: "running"}
    assert set(world.rows.holds) == {(app.document_id, held)}
    await hold.let_go()
    await _delete("tracker")
    assert await _names() == []


async def test_no_request_brings_an_app_up_while_it_is_deleted(
    world: OwnedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await world.made("tracker", "app")
    await world.brought_up(app)
    delete_objects = world.storage.delete_objects
    taken: list[object] = []

    async def asked_meanwhile(paths: Sequence[str]) -> None:
        taken.extend([await world.rows.take_hold(app.document_id, lane) for lane in get_args(Lane)])
        await delete_objects(paths)

    monkeypatch.setattr(world.storage, "delete_objects", asked_meanwhile)
    await _delete("tracker")

    assert taken == [None, None]
    assert await world.sandboxes() == {}


async def test_an_app_no_visitor_reached_is_deleted_with_no_sandbox_provider(
    world: OwnedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.made("tracker", "app")
    await world.brought_up(await world.made("board", "app"))
    monkeypatch.setattr(world.app._sandbox_holder, "_sandbox", None)

    await _delete("tracker")
    with pytest.raises(SandboxUnavailableError):
        await _delete("board")
    assert await _names() == ["board"]


async def test_a_delete_cut_at_the_files_is_run_again_from_the_record(
    world: OwnedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.brought_up(await world.made("tracker", "app"))

    async def failing(_paths: object) -> None:
        raise OSError("the store is down")

    with monkeypatch.context() as cut:
        cut.setattr(world.storage, "delete_objects", failing)
        with pytest.raises(OSError, match="the store is down"):
            await _delete("tracker")
    assert await _names() == ["tracker"]

    await _delete("tracker")
    assert (await _names(), world.storage.items, await world.sandboxes()) == ([], {}, {})


async def test_only_the_owner_deletes(world: OwnedWorld) -> None:
    await world.made("docs", visibility="shared", shared_with="*")
    with pytest.raises(RecordOutOfReachError):
        await _delete("docs", "bob")
    with pytest.raises(RecordOutOfReachError):
        await _delete("gone")
    assert await _names() == ["docs"]


async def test_with_no_storage_only_a_publication_without_files_is_deleted(
    world: OwnedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.made("docs")
    await publication_store().create(
        "talk", empty_body("page"), PublicationOwnership(owner="alice"), PublicationSettings(target="main")
    )
    monkeypatch.setattr(tai42_app.storage.resource_manager, "_provider", None)

    await _delete("talk")
    with pytest.raises(NoStorageProviderError):
        await _delete("docs")
    assert await _names() == ["docs"]


async def test_an_account_s_end_removes_its_publications_as_the_delete_does_and_leaves_another_s(
    world: OwnedWorld,
) -> None:
    await world.made("docs")
    await world.brought_up(await world.made("tracker", "app"))
    await world.made("notes", owner="bob")
    remove_with_owner = publication_registration().remove_with_owner
    assert remove_with_owner is not None

    gone = await remove_with_owner("alice", ["docs", "tracker", "notes", "gone"])

    assert list(gone) == ["docs", "tracker", "gone"]
    assert await _names() == ["notes"]
    assert len(world.storage.items) == 1
    assert await world.sandboxes() == {}
