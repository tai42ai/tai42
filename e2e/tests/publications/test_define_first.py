"""A publication made before its first publish: its address is reserved and says so, and what is published into it later
is its next version, under the settings it was made with."""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlsplit

import pytest

from tai42_e2e.httpapi import refusal_of
from tai42_e2e.publications import (
    NOTHING_PUBLISHED,
    PUBLICATIONS_PATH,
    PUBLISHING_PATH,
    assert_page,
    create_publication,
    publication_name,
    publication_path,
    publish_upload,
    upload_form,
    visit,
)
from tai42_e2e.session_setup import person
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:publishing", "kind:storage", "setting:seeded-access-control")

_FILES = {"index.html": b"<p>published later</p>"}


@pytest.mark.parametrize("kind", ["files", "app"])
async def test_a_publication_made_with_no_content_holds_its_address(
    sessions_stack: TaiStack, uniq: Callable[[str], str], kind: str
) -> None:
    api = person(sessions_stack, uniq)
    name = publication_name(uniq)
    created = await create_publication(api, name, kind)
    publishing = await api.get(PUBLISHING_PATH)
    assert created["address"] == f"{publishing['scheme']}://{name}.{publishing['domain']}"
    assert (created["kind"], created["live"]["version"], created["live"]["body"]["files"]) == (kind, 1, None)
    [version] = await api.get(publication_path(name, "/versions"))
    assert (version["is_live"], version["preview_answers"], version["preview_address"]) == (True, False, None)
    assert_page(await visit(sessions_stack, created["address"]), NOTHING_PUBLISHED)


async def test_the_first_publish_into_it_is_its_second_version_under_the_settings_it_was_made_with(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    name = publication_name(uniq)
    domain = f"{name}.localhost"
    created = await create_publication(api, name, "files", domain=domain)
    at_domain = urlsplit(created["address"])._replace(netloc=domain).geturl()
    assert_page(await visit(sessions_stack, at_domain), NOTHING_PUBLISHED)

    published = await publish_upload(api, name, _FILES)
    assert (published["version"], published["is_live"], published["address"]) == (2, True, created["address"])
    for address in (created["address"], at_domain):
        served = await visit(sessions_stack, address)
        assert (served.status_code, served.content) == (200, _FILES["index.html"])
    assert (await api.get(publication_path(name)))["settings"] == created["settings"]
    assert await refusal_of(api, "POST", publication_path(name, "/live"), json={"version": 1}) == (
        409,
        "v1 has no files",
    )


async def test_the_kind_is_named_once_and_kept(sessions_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = person(sessions_stack, uniq)
    name = publication_name(uniq)
    page_kinds = [kind["name"] for kind in (await api.get(PUBLISHING_PATH))["kinds"]]
    kinds = ", ".join(["files", "app", *page_kinds])

    async def refused_publish(**options: str) -> tuple[int, str]:
        content, headers = upload_form(_FILES, **options)
        return await refusal_of(api, "POST", publication_path(name, "/versions"), content=content, headers=headers)

    assert await refused_publish() == (400, f"name the kind: {kinds}")
    assert await refusal_of(api, "POST", PUBLICATIONS_PATH, json={"name": name, "kind": "e2e-none"}) == (
        400,
        f"no such kind: e2e-none; the kinds are {kinds}",
    )
    created = await create_publication(api, name, "files")
    assert await refused_publish(kind="app") == (409, f"{name} is a files publication")
    assert_page(await visit(sessions_stack, created["address"]), NOTHING_PUBLISHED)
