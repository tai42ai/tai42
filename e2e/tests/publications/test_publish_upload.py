"""A files publication published from an upload: one file served at its name, a folder's files at the paths the request
gives them, its ``index.html`` at the address. An upload with no file, or with a path outside the folder, is refused and
leaves no publication.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from tai42_e2e.httpapi import refusal_of
from tai42_e2e.publications import (
    publication_name,
    publication_path,
    publish_upload,
    upload_form,
    visit,
)
from tai42_e2e.session_setup import person
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import out_of_reach

pytestmark = pytest.mark.needs("kind:publishing", "kind:versioning", "kind:storage", "setting:seeded-access-control")


def _form_without_a_file() -> tuple[bytes, dict[str, str]]:
    """A multipart publish form whose one part is its ``kind``, and its headers."""
    form = httpx.Request("POST", "http://form", files={"kind": (None, "files")})
    return form.read(), {"Content-Type": form.headers["Content-Type"]}


async def test_one_uploaded_file_is_reached_at_the_bare_address_and_served_at_its_name(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    content = bytes(range(256))
    version = await publish_upload(
        person(sessions_stack, uniq), publication_name(uniq), {"été 1.pdf": content}, kind="files"
    )
    assert version["body"]["source"] == {"kind": "upload"}
    assert version["body"]["files"] == {"count": 1, "bytes": len(content)}

    redirect = await visit(sessions_stack, version["address"])
    assert (redirect.status_code, redirect.content) == (302, b"")
    assert redirect.headers["location"] == "/%C3%A9t%C3%A9%201.pdf"
    served = await visit(sessions_stack, f"{version['address']}{redirect.headers['location']}")
    assert (served.status_code, served.content) == (200, content)
    assert served.headers["content-type"] == "application/pdf"


async def test_an_uploaded_folder_s_page_answers_at_the_address_and_its_files_at_their_paths(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    files = {"index.html": b"<h1>Home</h1>", "docs/index.html": b"<h1>Docs</h1>", "docs/guide.txt": b"a guide"}
    version = await publish_upload(person(sessions_stack, uniq), publication_name(uniq), files, kind="files")
    assert version["body"]["files"] == {"count": len(files), "bytes": sum(map(len, files.values()))}

    for path, file, content_type in (
        ("/", "index.html", "text/html"),
        ("/docs/", "docs/index.html", "text/html"),
        ("/docs/guide.txt", "docs/guide.txt", "text/plain"),
    ):
        served = await visit(sessions_stack, f"{version['address']}{path}")
        assert (served.status_code, served.content) == (200, files[file])
        assert served.headers["content-type"] == content_type


async def test_an_upload_with_no_file_or_with_a_path_outside_the_folder_is_refused_and_makes_no_publication(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    name = publication_name(uniq)
    for (content, headers), refusal in (
        (_form_without_a_file(), "upload at least one file"),
        (upload_form({"../out.txt": b"out"}, kind="files"), "'../out.txt' is not the path of a file below a folder"),
    ):
        refused = await refusal_of(api, "POST", publication_path(name, "/versions"), content=content, headers=headers)
        assert refused == (400, refusal)
    assert await refusal_of(api, "GET", publication_path(name)) == (404, out_of_reach("publication", name))
