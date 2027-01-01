"""The publications' limits of one person, each set by an administrator's override and met at the write it bounds."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.publications import (
    NOT_LIVE_NOT_GRANTED,
    PUBLICATIONS_PATH,
    create_publication,
    grant_not_live,
    publication_name,
    publication_path,
    publish_upload,
    upload_form,
)
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import out_of_reach

pytestmark = pytest.mark.needs("kind:publishing", "kind:storage", "setting:seeded-access-control")

_FILES = {"index.html": b"<p>ten</p>", "style.css": b"p{}"}
_FILES_BYTES = sum(len(data) for data in _FILES.values())


async def _limited(stack: TaiStack, uniq: Callable[[str], str], **override: Any) -> tuple[str, ApiClient]:
    """A person under the ``override`` an administrator writes: its id and its client."""
    key = person_key(stack, uniq)
    await stack.api().put(f"/api/limits/{key.owner_id}", json=override)
    return key.owner_id, key.api(stack.base_url())


async def _refused_create(api: ApiClient, name: str, kind: str) -> tuple[int, str]:
    return await refusal_of(api, "POST", PUBLICATIONS_PATH, json={"name": name, "kind": kind})


async def _refused_upload(api: ApiClient, name: str, files: Mapping[str, bytes], **options: Any) -> tuple[int, str]:
    content, headers = upload_form(files, kind="files", **options)
    return await refusal_of(api, "POST", publication_path(name, "/versions"), content=content, headers=headers)


async def test_a_person_makes_no_more_publications_than_their_limit(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, api = await _limited(sessions_stack, uniq, max_publications=1)
    first, second = publication_name(uniq), publication_name(uniq)
    await create_publication(api, first, "files")
    refusal = (429, "you have 1 of 1 publications")
    assert await _refused_create(api, second, "files") == refusal
    assert await _refused_upload(api, second, _FILES) == refusal
    # A version of the one they have is no new publication.
    assert (await publish_upload(api, first, _FILES))["version"] == 2

    await sessions_stack.api().put(f"/api/limits/{owner}", json={"max_publications": None})
    await create_publication(api, second, "files")
    figures = (await api.get("/api/me/limits"))["max_publications"]
    assert figures["used"] == 2
    assert figures["limit"] > 2


async def test_a_person_makes_no_more_apps_than_their_limit(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, api = await _limited(sessions_stack, uniq, max_apps=1)
    await create_publication(api, publication_name(uniq), "app")
    assert await _refused_create(api, publication_name(uniq), "app") == (429, "you have 1 of 1 apps")
    await create_publication(api, publication_name(uniq), "files")
    limits = await api.get("/api/me/limits")
    assert (limits["max_apps"], limits["max_publications"]["used"]) == ({"limit": 1, "used": 1}, 2)


async def test_a_version_over_the_person_s_size_is_refused_and_makes_nothing(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, api = await _limited(sessions_stack, uniq, max_publication_version_bytes=_FILES_BYTES)
    name = publication_name(uniq)
    larger = {**_FILES, "more.txt": b"1"}
    assert await _refused_upload(api, name, larger) == (
        413,
        f"the files are {_FILES_BYTES + 1} bytes; a version may be at most {_FILES_BYTES}",
    )
    assert await refusal_of(api, "GET", publication_path(name)) == (404, out_of_reach("publication", name))
    published = await publish_upload(api, name, _FILES, kind="files")
    assert published["body"]["files"] == {"count": len(_FILES), "bytes": _FILES_BYTES}


async def test_a_person_publishes_without_going_live_once_granted(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(sessions_stack, uniq)
    api = key.api(sessions_stack.base_url())
    name = publication_name(uniq)
    await create_publication(api, name, "files")
    assert await _refused_upload(api, name, _FILES, live=False) == (403, NOT_LIVE_NOT_GRANTED)
    await grant_not_live(sessions_stack.api(), key.owner_id)
    assert (await publish_upload(api, name, _FILES, live=False))["is_live"] is False


async def test_an_override_above_the_deployment_s_largest_version_is_refused(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    admin, path = sessions_stack.api(), f"/api/limits/{person_key(sessions_stack, uniq).owner_id}"
    largest = (await admin.get(path))["defaults"]["max_publication_version_bytes"]
    assert await refusal_of(admin, "PUT", path, json={"max_publication_version_bytes": largest + 1}) == (
        400,
        f"max_publication_version_bytes must be at most {largest}, the deployment's largest version",
    )
    assert (await admin.get(path))["override"] == {}
