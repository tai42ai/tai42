"""A version published without going live: the grant it needs, the address it has, and its going live."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from tai42_skeleton.operations.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from tai42_skeleton.operations.publications.publish import go_live, publish_version
from tai42_skeleton.operations.publications.settings_write import save_publication_settings
from tai42_skeleton.operations.publications.views import PublishedVersionView
from tai42_skeleton.publications import kinds
from tai42_skeleton.publications.settings_store import publication_settings_store
from tai42_skeleton.publications.store import publication_store

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.publications_pg import FakePublicationsPg
from ._pages import PagesKind
from ._publishing_world import SESSION, PublishingWorld, stand_publishing_world

pytestmark = pytest.mark.usefixtures("process_app_bound", "publications_pg")


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch) -> PublishingWorld:
    """``alice`` may publish without going live, from the folder ``site`` of her session."""
    world = stand_publishing_world(monkeypatch)
    world.limit(publish_not_live=True)
    world.put_folder("site", {"index.html": b"<p>hi</p>"})
    return world


@pytest.fixture(autouse=True)
def alice() -> Iterator[None]:
    with bound_caller_identity("alice"):
        yield


async def _publish(**given: Any) -> PublishedVersionView:
    return await publish_version("notes", session=SESSION, path="site", **given)


async def _publish_app(**given: Any) -> PublishedVersionView:
    return await _publish(**{"kind": "app", "start": "run", "port": 8000, **given})


async def _test_token() -> str | None:
    record = await publication_store().get("notes")
    return (await publication_settings_store().get(record.document_id)).test_token


async def test_without_the_grant_it_is_refused_and_nothing_is_written(
    world: PublishingWorld, publications_pg: FakePublicationsPg
) -> None:
    world.limit(publish_not_live=False)
    with pytest.raises(ForbiddenError, match=r"^publishing without going live is not in your limits$"):
        await _publish(kind="files", live=False)
    assert (publications_pg.documents, world.storage.items) == ([], {})


async def test_a_page_kind_has_nothing_to_stage() -> None:
    kinds.register_page_kind(PagesKind())
    try:
        with pytest.raises(BadRequestError, match=r"^a pages publication has nothing to stage$"):
            await _publish(kind="pages", live=False)
    finally:
        kinds.reset_page_kind_registry()


async def test_a_version_not_live_leaves_the_live_one_and_answers_at_its_own_address() -> None:
    first = await _publish(kind="files")
    second = await _publish(live=False)

    assert (second.version, second.is_live, second.preview_answers) == (2, False, True)
    assert second.body.preview not in (None, first.body.preview)
    assert second.preview_address is not None
    assert str(second.body.preview) in second.preview_address
    assert (await publication_store().get("notes")).live.version == 1


async def test_a_first_publish_not_live_makes_an_empty_live_version_before_it() -> None:
    made = await _publish(kind="files", live=False)

    empty, content = await publication_store().versions("notes")
    assert (empty.version, empty.is_current, "files" in empty.body) == (1, True, False)
    assert (content.version, content.is_current) == (made.version, False) == (2, False)
    assert empty.body["store"] == made.body.store


async def test_a_first_publish_not_live_whose_files_do_not_land_leaves_no_publication(
    world: PublishingWorld, publications_pg: FakePublicationsPg
) -> None:
    world.storage.room = 0
    with pytest.raises(ConnectionError):
        await _publish(kind="files", live=False)
    assert (publications_pg.documents, world.storage.items) == ([], {})


async def test_an_app_s_version_not_live_is_its_version_under_test_until_the_next_one() -> None:
    first = await _publish_app(live=False)
    assert first.is_test
    assert await _test_token() == first.body.preview

    second = await _publish_app(live=False)
    assert second.is_test
    assert await _test_token() == second.body.preview != first.body.preview


async def test_a_save_of_the_settings_leaves_the_version_under_test() -> None:
    await _publish_app()
    under_test = await _publish_app(live=False)

    await save_publication_settings("notes", domain="www.example.org")

    assert await _test_token() == under_test.body.preview
    assert (await publication_store().get("notes")).live.version == 1


async def test_an_app_first_published_not_live_has_no_start_to_carry() -> None:
    await _publish_app(live=False)
    with pytest.raises(BadRequestError, match=r"^an app needs a start command and a port$"):
        await _publish(live=False)


async def test_going_live_makes_the_version_the_live_one_and_no_new_version() -> None:
    await _publish_app()
    await _publish_app(live=False)

    view = await go_live("notes", 2)

    assert (view.live.version, view.test) == (2, None)
    assert await _test_token() is None
    assert len(await publication_store().versions("notes")) == 2


async def test_going_live_refuses_the_live_version_an_empty_one_and_a_missing_one() -> None:
    await _publish(kind="files", live=False)
    with pytest.raises(ConflictError, match=r"^v1 is live$"):
        await go_live("notes", 1)
    await go_live("notes", 2)
    with pytest.raises(ConflictError, match=r"^v1 has no files$"):
        await go_live("notes", 1)
    with pytest.raises(NotFoundError, match=r"^publication notes has no version 9$"):
        await go_live("notes", 9)
