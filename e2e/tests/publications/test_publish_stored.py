"""A files publication published from storage: a stored file or a stored folder, the caller's own or one shared with the
caller, each file at its path below the folder. The version is a copy: a stored file deleted or no longer shared stays
published. What the caller does not read is no source.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

import pytest

from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.publications import (
    NOTHING_HERE,
    assert_page,
    publication_name,
    publication_path,
    publish,
    visit,
)
from tai42_e2e.session_setup import person, person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import out_of_reach

pytestmark = pytest.mark.needs("kind:publishing", "kind:versioning", "kind:storage", "setting:seeded-access-control")

#: The stored files' path.
RESOURCES_PATH = "/api/storage/resources"


async def _stored_folder(api: ApiClient, uniq: Callable[[str], str], files: Mapping[str, str]) -> str:
    """A folder of storage holding the caller's ``files``, the text of each by its path below it."""
    folder = f"{uniq('stored')}/site"
    for path, text in files.items():
        await api.post(RESOURCES_PATH, json={"id": f"{folder}/{path}", "content_text": text})
    return folder


async def _assert_served(stack: TaiStack, url: str, content: bytes, content_type: str) -> None:
    served = await visit(stack, url)
    assert (served.status_code, served.content) == (200, content)
    assert served.headers["content-type"] == content_type


async def test_a_stored_file_is_published_at_its_name_and_stays_after_it_is_deleted(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    stored = f"{await _stored_folder(api, uniq, {'report.txt': 'a report'})}/report.txt"
    version = await publish(api, publication_name(uniq), stored=stored, kind="files")
    assert version["body"]["source"] == {"kind": "stored", "stored": stored}
    assert version["body"]["files"] == {"count": 1, "bytes": len(b"a report")}

    await api.delete(f"{RESOURCES_PATH}/{stored}")
    redirect = await visit(sessions_stack, version["address"])
    assert (redirect.status_code, redirect.headers["location"]) == (302, "/report.txt")
    await _assert_served(sessions_stack, f"{version['address']}/report.txt", b"a report", "text/plain")


async def test_a_stored_folder_is_published_with_its_files_at_their_paths_below_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    folder = await _stored_folder(api, uniq, {"index.html": "<h1>Home</h1>", "assets/site.css": "h1 {}"})
    version = await publish(api, publication_name(uniq), stored=folder, kind="files")
    assert version["body"]["files"]["count"] == 2

    await _assert_served(sessions_stack, version["address"], b"<h1>Home</h1>", "text/html")
    await _assert_served(sessions_stack, f"{version['address']}/assets/site.css", b"h1 {}", "text/css")
    assert_page(await visit(sessions_stack, f"{version['address']}/{folder}/index.html"), NOTHING_HERE)


async def test_what_is_shared_with_the_caller_is_published_and_stays_after_the_share_ends(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = person(sessions_stack, uniq)
    reader = person_key(sessions_stack, uniq)
    reading = reader.api(sessions_stack.base_url())
    folder = await _stored_folder(owner, uniq, {"index.html": "<h1>Shared</h1>", "private.txt": "private"})
    shared = f"{folder}/index.html"
    await owner.post(f"{RESOURCES_PATH}/{shared}/share", json={"with": [reader.owner_id]})

    from_file = await publish(reading, publication_name(uniq), stored=shared, kind="files")
    from_folder = await publish(reading, publication_name(uniq), stored=folder, kind="files")
    await owner.post(f"{RESOURCES_PATH}/{shared}/unshare")
    for version in (from_file, from_folder):
        # Of the folder, only the file the caller reads is taken.
        assert version["body"]["files"]["count"] == 1
        await _assert_served(sessions_stack, version["address"], b"<h1>Shared</h1>", "text/html")
        assert_page(await visit(sessions_stack, f"{version['address']}/private.txt"), NOTHING_HERE)


async def test_a_stored_file_or_folder_the_caller_does_not_read_is_refused_and_makes_no_publication(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    folder = await _stored_folder(person(sessions_stack, uniq), uniq, {"private.txt": "private"})
    api = person(sessions_stack, uniq)
    name = publication_name(uniq)
    for stored in (f"{folder}/private.txt", folder, f"{uniq('missing')}/site"):
        body = {"stored": stored, "kind": "files"}
        refused = await refusal_of(api, "POST", publication_path(name, "/versions"), json=body)
        assert refused == (404, f"no stored file at {stored}")
    assert await refusal_of(api, "GET", publication_path(name)) == (404, out_of_reach("publication", name))
