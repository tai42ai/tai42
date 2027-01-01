"""A publication's name is its address: a rename and a delete leave nothing at the old ones, a go-live with an older
version moves what the address serves and nothing else, and a name that is no label or is taken is refused."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.httpapi import refusal_of
from tai42_e2e.publications import (
    NOTHING_HERE,
    PUBLICATIONS_PATH,
    assert_page,
    create_publication,
    go_live,
    publication_name,
    publication_path,
    publish_upload,
    save_settings,
    upload_form,
    visit,
)
from tai42_e2e.session_setup import person
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import out_of_reach

pytestmark = pytest.mark.needs("kind:publishing", "kind:storage", "setting:seeded-access-control")

_FIRST = {"index.html": b"<p>first</p>"}
_SECOND = {"index.html": b"<p>second</p>"}

_NAME_RULE = (
    "a name is lower-case letters, digits and hyphens, no two in a row, at most 53, a letter or digit first and last"
)
_NO_NAMES = ["Upper", "two--hyphens", "-first", "last-", "a.dot", "under_score", "n" * 54]


async def test_a_rename_moves_the_address_and_ends_the_old_preview_links(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    old, new = publication_name(uniq), publication_name(uniq)
    published = await publish_upload(api, old, _FIRST, kind="files")
    before = await visit(sessions_stack, published["address"])
    assert (before.status_code, before.content) == (200, _FIRST["index.html"])

    renamed = await api.post(publication_path(old, "/rename"), json={"new_name": new})
    assert renamed["name"] == new
    assert_page(await visit(sessions_stack, published["address"]), NOTHING_HERE)
    assert_page(await visit(sessions_stack, published["preview_address"]), NOTHING_HERE)

    [version] = await api.get(publication_path(new, "/versions"))
    assert version["preview_address"] != published["preview_address"]
    for address in (renamed["address"], version["preview_address"]):
        served = await visit(sessions_stack, address)
        assert (served.status_code, served.content) == (200, _FIRST["index.html"])
        assert served.headers["ETag"] == before.headers["ETag"]
    assert await refusal_of(api, "GET", publication_path(old)) == (404, out_of_reach("publication", old))


async def test_a_go_live_with_an_older_version_serves_it_again_and_leaves_the_settings(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    name = publication_name(uniq)
    address = (await publish_upload(api, name, _FIRST, kind="files"))["address"]
    first = await visit(sessions_stack, address)
    await save_settings(api, name, domain=f"{name}.localhost")
    await publish_upload(api, name, _SECOND)
    second = await visit(sessions_stack, address)
    assert second.content == _SECOND["index.html"]
    assert second.headers["ETag"] != first.headers["ETag"]
    settings = (await api.get(publication_path(name)))["settings"]
    assert settings["domain"] == f"{name}.localhost"

    live = await go_live(api, name, 1)
    assert (live["live"]["version"], live["settings"]) == (1, settings)
    again = await visit(sessions_stack, address)
    assert (again.content, again.headers["ETag"]) == (first.content, first.headers["ETag"])
    versions = await api.get(publication_path(name, "/versions"))
    assert [(version["version"], version["is_live"]) for version in versions] == [(1, True), (2, False)]
    assert await refusal_of(api, "POST", publication_path(name, "/live"), json={"version": 1}) == (409, "v1 is live")


async def test_a_delete_leaves_nothing_at_the_addresses_and_frees_the_name(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    name = publication_name(uniq)
    published = await publish_upload(api, name, _FIRST, kind="files")
    assert (await api.get("/api/me/limits"))["max_publications"]["used"] == 1

    assert await api.delete(publication_path(name)) == {"name": name}
    assert_page(await visit(sessions_stack, published["address"]), NOTHING_HERE)
    assert_page(await visit(sessions_stack, published["preview_address"]), NOTHING_HERE)
    assert await refusal_of(api, "GET", publication_path(name)) == (404, out_of_reach("publication", name))
    assert (await api.get("/api/me/limits"))["max_publications"]["used"] == 0

    another = person(sessions_stack, uniq)
    again = await publish_upload(another, name, _SECOND, kind="files")
    assert (again["version"], again["address"]) == (1, published["address"])
    assert (await visit(sessions_stack, again["address"])).content == _SECOND["index.html"]
    assert_page(await visit(sessions_stack, published["preview_address"]), NOTHING_HERE)


@pytest.mark.parametrize("no_name", _NO_NAMES)
async def test_a_name_that_is_no_label_is_refused_at_the_create_and_at_the_rename(
    sessions_stack: TaiStack, uniq: Callable[[str], str], no_name: str
) -> None:
    api = person(sessions_stack, uniq)
    created = {"name": no_name, "kind": "files"}
    assert await refusal_of(api, "POST", PUBLICATIONS_PATH, json=created) == (400, _NAME_RULE)
    name = publication_name(uniq)
    await create_publication(api, name, "files")
    renamed = {"new_name": no_name}
    assert await refusal_of(api, "POST", publication_path(name, "/rename"), json=renamed) == (400, _NAME_RULE)


async def test_a_name_another_person_holds_is_refused_at_every_write_that_would_take_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    taken, own = publication_name(uniq), publication_name(uniq)
    published = await publish_upload(person(sessions_stack, uniq), taken, _FIRST, kind="files")
    api = person(sessions_stack, uniq)
    await create_publication(api, own, "files")

    refusal = (409, f"a publication named {taken} exists")
    assert await refusal_of(api, "POST", PUBLICATIONS_PATH, json={"name": taken, "kind": "files"}) == refusal
    assert await refusal_of(api, "POST", publication_path(own, "/rename"), json={"new_name": taken}) == refusal
    content, headers = upload_form(_SECOND, kind="files")
    versions = publication_path(taken, "/versions")
    assert await refusal_of(api, "POST", versions, content=content, headers=headers) == refusal
    assert (await visit(sessions_stack, published["address"])).content == _FIRST["index.html"]
